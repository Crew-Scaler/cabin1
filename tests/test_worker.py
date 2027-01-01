"""Tests of the worker (unit C4, design sections 5, 6 and 11).

The worker is a real process. Run as ``test_worker.py --worker FOLDER REQUEST``
this file is that process, with the modules of the other units, the clock and
``caffeinate`` replaced by small fakes that the test controls through files.
"""

# One file on purpose: unit C4 owns this test module and its fakes only.
# pylint: disable=too-many-lines
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO
from unittest import mock

from kit import env as kit_env
from kit.clock import FakeClock, OffsetClock

from cabin1 import (
    backup,
    contract,
    defaults,
    execute,
    locks,
    operations,
    recovery,
    sbx,
    state,
    worker,
)

PROJECT = "t-1"
SANDBOX = "cabin1-t-1"
Replace = Callable[[Any, str, Any], None]

RUN = contract.Command(
    name="run",
    handler=contract.Stub("C4"),
    lock=contract.Lock.JOB,
    steps=("record", "start"),
    options=(),
    example=(),
    uses_sandbox=True,
)
WORK = contract.Command(
    name="work",
    handler=contract.Stub("C4"),
    lock=contract.Lock.EXCLUSIVE,
    steps=("one",),
    options=(),
    example=(),
    uses_sandbox=True,
)

_DEFAULTS: dict[str, Any] = {
    "recovery_warns": False,
    "exit": None,  # exit code of the session once it ends
    "stopped": False,
    "stop": "ok",  # ok, stuck or error
    "exposed": [],  # messages, or "error", or "bug"
    "out": "",
    "err": "",
    "busy": False,
    "full": False,  # no place for another sandbox
    "blocked": False,
    "repairs": [],
    "start_fails": False,
    "ls_fails": False,
    "settle_fails": False,
    "kill_at": "",
    "hold": False,  # the session does not look at anything yet
    "limits": {},
}


class World:
    """The fake host: a control file that the test writes, and a log."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.control = root / "control.json"
        self.log = root / "log.jsonl"
        self.state = root / "state"
        self.clock = root / "clock.json"
        self.caffeinate = root / "caffeinate"

    def create(self) -> FakeClock:
        """Set up the files of a new host."""
        self.state.mkdir()
        self.control.write_text(json.dumps(_DEFAULTS), "utf-8")
        self.caffeinate.write_text(
            f"#!{sys.executable} -BI\n"
            "import json, os, sys, time\n"
            "parent = os.getppid()\n"
            f"with open({str(self.log)!r}, 'a') as log:\n"
            "    log.write(json.dumps({'event': 'caffeinate', 'argv': sys.argv[1:],\n"
            "        'pid': os.getpid(), 'parent': parent}) + '\\n')\n"
            "end = time.monotonic() + 60\n"
            "while os.getppid() == parent and time.monotonic() < end:\n"
            "    time.sleep(0.02)\n",
            "utf-8",
        )
        self.caffeinate.chmod(0o700)
        return FakeClock(self.clock)

    def read(self) -> dict[str, Any]:
        """Return the control values."""
        found: dict[str, Any] = json.loads(self.control.read_text("utf-8"))
        return found

    def set(self, **changes: Any) -> None:
        """Change control values."""
        with open(self.root / "control.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            draft = self.root / "control.tmp"
            draft.write_text(json.dumps({**self.read(), **changes}), "utf-8")
            os.replace(draft, self.control)

    def note(self, event: str, **fields: Any) -> None:
        """Add a line to the log."""
        with open(self.log, "a", encoding="utf-8") as log:
            log.write(json.dumps({"event": event, **fields}) + "\n")

    def events(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return the logged events, all or those of one name."""
        if not self.log.exists():
            return []
        lines = self.log.read_text("utf-8").splitlines()
        found = [json.loads(line) for line in lines]
        return [e for e in found if name is None or e["event"] == name]

    def names(self) -> list[str]:
        """Return the names of the logged events in order."""
        return [e["event"] for e in self.events()]


class FakeSession:
    """A held ``sbx exec`` that ends when the control file says so."""

    def __init__(self, world: World) -> None:
        self.world = world

    def wait(self, timeout_s: float | None) -> int | None:
        """Return the exit code, or None if it still runs."""
        end = time.monotonic() + (timeout_s or 0)
        while True:
            control = self.world.read()
            if control["hold"]:
                time.sleep(0.01)
                continue
            if control["stopped"]:
                return 137
            if control["exit"] is not None:
                return int(control["exit"])
            if time.monotonic() >= end:
                return None
            time.sleep(0.01)

    def end(self) -> None:
        """Note that the session was ended."""
        self.world.note("end")


class FakeSbx:
    """The two calls of ``sbx.Sbx`` that the worker makes."""

    def __init__(self, world: World) -> None:
        self.world = world

    # pylint: disable-next=too-many-arguments  # the signature of Sbx.start
    def start(
        self,
        name: str,
        argv: list[str],
        *,
        stdin: BinaryIO | None,
        stdout: BinaryIO,
        stderr: BinaryIO,
    ) -> FakeSession:
        """Write the scripted output and note how the worker was started."""
        control = self.world.read()
        if control["start_fails"]:
            raise contract.CabinError(
                contract.Exit.PREREQUISITE,
                "sbx is not signed in.",
                next=contract.ASK_OWNER,
            )
        stdout.write(control["out"].encode())
        stdout.flush()
        stderr.write(control["err"].encode())
        stderr.flush()
        self.world.note(
            "start",
            name=name,
            argv=argv,
            stdin=stdin is not None,
            pid=os.getpid(),
            sid=os.getsid(0),
            pipes=[stat.S_ISFIFO(os.fstat(n).st_mode) for n in (0, 1, 2)],
            mark=os.environ.get("CABIN1_WORKER_MARK"),
        )
        return FakeSession(self.world)

    def ls(self) -> list[sbx.SandboxInfo]:
        """List the one sandbox."""
        control = self.world.read()
        if control["ls_fails"]:
            raise contract.CabinError(
                contract.Exit.TEMPORARY, "sbx does not answer.", next=contract.ASK_OWNER
            )
        status = "stopped" if control["stopped"] else "running"
        return [sbx.SandboxInfo(SANDBOX, "id-1", status, "")]

    def responds(self, name: str) -> bool:
        """Answer the probe that comes before a command."""
        assert name == SANDBOX  # nosec B101  # the fake knows one sandbox
        return True

    def probe(self, name: str, argv: list[str]) -> sbx.Completed:
        """Answer ``df`` for a full disk."""
        self.world.note("probe", name=name, argv=argv)
        table = "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
        row = "/dev/vda 20971520 20866000 0 100% /\n"
        return sbx.Completed(0, (table + row).encode())


_real_read = state.read_record


def _read_record(path: Path, warnings: list[str]) -> dict[str, Any] | None:
    if path == contract.paths().config:  # damage of it is handled for real
        return _real_read(path, warnings)
    # The fake finds no damaged file.
    if not path.exists():
        return None
    found: dict[str, Any] = json.loads(path.read_text("utf-8"))
    return found


def _write_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    draft.write_text(json.dumps(record), "utf-8")
    os.replace(draft, path)


@contextlib.contextmanager
def _file_lock(path: Path, wait_s: float = 0.0) -> Iterator[bool]:
    del wait_s  # the worker never waits for its own job lock
    with open(path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _is_locked(path: Path) -> bool:
    with open(path, "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


class FakeOperation:
    """An operation record: written when opened, removed on a normal end."""

    def __init__(self, ctx: contract.Context, path: Path) -> None:
        self.ctx = ctx
        self.path = path
        self.id = path.stem
        self.record: dict[str, Any] = {"step": "", "data": {}}
        _write_record(path, self.record)

    def step(self, name: str) -> None:
        """Record the step, then tell the context."""
        self.record["step"] = name
        _write_record(self.path, self.record)
        self.ctx.step(name)

    def note(self, **data: Any) -> None:
        """Add to the data of the record."""
        self.record["data"].update(data)
        _write_record(self.path, self.record)


def _limits(world: World) -> contract.Limits:
    text = (contract.share_dir() / "limits.json").read_text("utf-8")
    shipped = contract.Limits.from_json(json.loads(text))
    return dataclasses.replace(shipped, **world.read()["limits"])


def _project(project: str, warnings: list[str]) -> dict[str, Any] | None:
    del warnings
    if project != PROJECT:
        return None
    return {"project": project, "sandbox": SANDBOX, "sandbox_id": "id-1"}


def _install_locks(world: World, replace: Replace) -> None:
    """Replace the calls of units C2."""

    @contextlib.contextmanager
    def places(
        names: list[str], limit: int, running: Callable[[], Any], wait_s: float
    ) -> Iterator[None]:
        world.note(
            "places",
            names=list(names),
            limit=limit,
            running=list(running()),
            wait_s=wait_s,
        )
        if world.read()["full"]:
            raise contract.CabinError(
                contract.Exit.CONFLICT, "No place.", next=contract.ASK_OWNER
            )
        try:
            yield
        finally:
            world.note("places-released")

    @contextlib.contextmanager
    def using(
        ctx: contract.Context,
        project: str,
        mode: contract.Lock,
        wait_s: float,
        holder: contract.Active | None = None,
    ) -> Iterator[None]:
        if ctx.command.lock is not mode:
            raise AssertionError(f"the lock of {ctx.command.name} is not {mode}")
        world.note(
            "using", project=project, mode=mode.value, wait_s=wait_s, holder=holder
        )
        if world.read()["busy"]:
            raise contract.CabinError(
                contract.Exit.CONFLICT,
                "The project is busy.",
                next=contract.ASK_OWNER,
                active={"id": "other", "command": "install", "deadline": None},
            )
        try:
            yield
        finally:
            world.note("released")

    @contextlib.contextmanager
    def operation(
        ctx: contract.Context, project: str, sandbox: str, sandbox_id: str | None
    ) -> Iterator[FakeOperation]:
        world.note("operation", project=project, sandbox=sandbox, sandbox_id=sandbox_id)
        path = world.state / "open-operation.json"
        yield FakeOperation(ctx, path)
        path.unlink()

    replace(locks, "file_lock", _file_lock)
    replace(locks, "is_locked", _is_locked)
    replace(locks, "places", places)
    replace(operations, "using", using)
    replace(operations, "operation", operation)


def _install_checks(world: World, replace: Replace) -> None:
    """Replace the calls of units C3, C7 and C9."""

    def require_ready(_ctx: contract.Context, project: str) -> None:
        world.note("require_ready", project=project)
        if world.read()["blocked"]:
            raise contract.CabinError(
                contract.Exit.REFUSED, "Global allow rule.", next=contract.ASK_OWNER
            )

    def exposed(_ctx: contract.Context, name: str) -> list[contract.Finding]:
        world.note("exposed", name=name)
        found = world.read()["exposed"]
        if found == "error":
            raise contract.CabinError(
                contract.Exit.TEMPORARY, "sbx does not answer.", next=contract.ASK_OWNER
            )
        if found == "bug":
            raise RuntimeError("boom")
        return [contract.Finding("ports", contract.Effect.BLOCKED, m) for m in found]

    def prepare(_ctx: contract.Context, project: str, wait_s: float) -> list[str]:
        world.note("prepare", project=project, wait_s=wait_s)
        return list(world.read()["repairs"])

    def stop_sandbox(_ctx: contract.Context, name: str) -> bool:
        folder = world.state / "projects" / PROJECT / "jobs"
        marked = [
            json.loads(path.read_text("utf-8")).get("stopped")
            for path in folder.glob("*.json")
        ]
        world.note("stop", name=name, marked=marked)
        mode = world.read()["stop"]
        if mode == "error":
            raise contract.CabinError(
                contract.Exit.TEMPORARY, "sbx does not answer.", next=contract.ASK_OWNER
            )
        if mode == "stuck":
            return False
        world.set(stopped=True)
        return True

    def record_pending_stop(project: str, reason: str) -> None:
        world.note("pending-stop", project=project, reason=reason)

    def settle_pending_stop(
        _ctx: contract.Context, project: str, wait_s: float
    ) -> bool:
        world.note("settle", project=project, wait_s=wait_s)
        if world.read()["settle_fails"]:
            raise contract.CabinError(
                contract.Exit.TEMPORARY, "The stop failed.", next=contract.ASK_OWNER
            )
        return False

    replace(defaults, "require_ready", require_ready)
    replace(defaults, "exposed", exposed)
    replace(recovery, "prepare", prepare)
    replace(recovery, "stop_sandbox", stop_sandbox)
    replace(execute, "record_pending_stop", record_pending_stop)
    replace(execute, "settle_pending_stop", settle_pending_stop)


def _tasks(world: World) -> dict[str, Any]:
    """The tasks that a test can give to the worker."""

    def good(ctx: contract.Context, record: contract.JobRecord) -> int:
        ctx.step("one")
        ctx.warn("The task warns.")
        record["data"]["made"] = record["data"]["wanted"] + 1
        return 0

    def three(_ctx: contract.Context, _record: contract.JobRecord) -> int:
        return 3

    def refused(ctx: contract.Context, _record: contract.JobRecord) -> int:
        ctx.changing()
        raise contract.CabinError(
            contract.Exit.TEMPORARY,
            "The registry is unavailable.",
            next="cabin1 install --project t-1",
            retryable=True,
            retry_after_s=30,
        )

    def crash(_ctx: contract.Context, _record: contract.JobRecord) -> int:
        raise RuntimeError("boom")

    def until_stopped(_ctx: contract.Context, _record: contract.JobRecord) -> int:
        world.note("task-waits")
        end = time.monotonic() + 60
        while not world.read()["stopped"] and time.monotonic() < end:
            time.sleep(0.01)
        raise contract.CabinError(
            contract.Exit.CUT_OFF, "The sandbox stopped.", next=contract.ASK_OWNER
        )

    def deaf(_ctx: contract.Context, _record: contract.JobRecord) -> int:
        world.note("task-waits")
        time.sleep(60)
        return 0

    return {
        "good": good,
        "three": three,
        "refused": refused,
        "crash": crash,
        "until-stopped": until_stopped,
        "deaf": deaf,
    }


def install(world: World, replace: Replace) -> None:
    """Replace everything that the worker reaches outside its own module."""
    replace(contract, "state_root", lambda: world.state)
    replace(contract, "CLOCK", OffsetClock(world.clock))
    replace(contract, "discover", lambda: contract.Registry.of([RUN, WORK]))
    replace(contract, "declared", lambda name: [_tasks(world)])
    replace(state, "read_record", _read_record)
    replace(state, "write_record", _write_record)
    replace(state, "load_limits", lambda: _limits(world))
    replace(state, "load_project", _project)
    replace(sbx, "Sbx", lambda limits: FakeSbx(world))
    replace(worker, "CAFFEINATE", str(world.caffeinate))
    _install_locks(world, replace)
    _install_checks(world, replace)

    def recovery_point(ctx: contract.Context, project: str) -> None:
        world.note("recovery-point", project=project)
        if world.read()["recovery_warns"]:
            ctx.warn("No recovery point was made: a test.")

    replace(backup, "recovery_point", recovery_point)


def as_worker(root: Path, argv: list[str]) -> int:
    """Run as the worker process of a test."""
    world = World(root)
    install(world, setattr)
    declared = contract.Context.step

    def step(ctx: contract.Context, name: str) -> None:
        declared(ctx, name)
        world.note("step", name=name)
        if world.read()["kill_at"] == name:
            os.kill(os.getpid(), signal.SIGKILL)

    setattr(contract.Context, "step", step)
    # The request comes on stdin, as with the worker of the product.
    return worker.main([*argv, sys.stdin.read()])


# pylint: disable-next=too-many-public-methods
class WorkerCase(unittest.TestCase):
    """One fake host, and helpers to start jobs on it."""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.world = World(folder)
        self.clock = self.world.create()
        install(self.world, self.replace)
        launcher = [sys.executable, str(Path(__file__)), "--worker", str(folder)]
        self.replace(worker, "_command_line", lambda: list(launcher))
        self.addCleanup(self.end_workers)
        self.ctx = self.context(RUN)

    def replace(self, target: Any, name: str, value: Any) -> None:
        """Replace an attribute until the test ends."""
        patcher = mock.patch.object(target, name, value, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def end_workers(self) -> None:
        """End and reap what a test left running."""
        for process in getattr(worker, "_STARTED", []):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=30)
        getattr(worker, "_STARTED", []).clear()

    def context(
        self, command: contract.Command, wait: int | None = None
    ) -> contract.Context:
        """Return the context of the command that starts a job."""
        return contract.Context(command, {"project": PROJECT, "wait": wait})

    def start(self, timeout_s: int = 3600, **changes: Any) -> contract.JobRecord:
        """Start a run job."""
        values: dict[str, Any] = {"argv": ["make", "all"], **changes}
        return worker.start(
            self.ctx, PROJECT, contract.JobKind.RUN, timeout_s=timeout_s, **values
        )

    def start_task(self, task: str, timeout_s: int = 3600) -> contract.JobRecord:
        """Start a job of another kind."""
        self.ctx = self.context(WORK)
        return worker.start(
            self.ctx,
            PROJECT,
            contract.JobKind.BACKUP,
            timeout_s=timeout_s,
            task=task,
            data={"wanted": 1},
        )

    def refused(self, call: Callable[[], object]) -> contract.CabinError:
        """Return the error that the call raises."""
        with self.assertRaises(contract.CabinError) as caught:
            call()
        return caught.exception

    def reap(self) -> None:
        """Wait until the last worker process has ended."""
        getattr(worker, "_STARTED")[-1].wait(timeout=30)

    def ended(self, record: contract.JobRecord) -> contract.JobRecord:
        """Wait for the end of the job and of its worker."""
        found = worker.wait(PROJECT, record["id"], 30)
        self.reap()
        self.assertNotEqual(found["state"], "running")
        return found

    def until(self, condition: Callable[[], object]) -> None:
        """Wait until the condition holds."""
        end = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), end, self.world.events())
            time.sleep(0.01)

    def read(self, record: contract.JobRecord) -> contract.JobRecord:
        """Return the job as ``job`` reads it now."""
        found = worker.job(PROJECT, record["id"], [])
        if found is None:
            raise AssertionError(f"job {record['id']} is gone")
        return found

    def still_running(self, record: contract.JobRecord) -> None:
        """Give the worker some turns and see that the job goes on."""
        time.sleep(0.6)
        self.assertEqual(self.read(record)["state"], "running")

    def jobs_folder(self) -> Path:
        """Return the folder of the job records."""
        return self.world.state / "projects" / PROJECT / "jobs"

    def operation_is_open(self) -> bool:
        """Tell whether an operation record is left."""
        return (self.world.state / "open-operation.json").exists()

    def stops(self) -> int:
        """Return how often the sandbox was stopped."""
        return len(self.world.events("stop"))


class StartTest(WorkerCase):
    """Starting a job: its record, its process and what it holds."""

    def test_record_of_a_running_job(self) -> None:
        """The job is recorded as running when start returns."""
        record = self.start()
        self.assertEqual(record["state"], "running")
        self.assertEqual(record["format"], contract.FORMAT)
        self.assertTrue(contract.valid_id(record["id"]))
        self.assertEqual(
            (record["project"], record["sandbox_id"], record["kind"]),
            (PROJECT, "id-1", "run"),
        )
        self.assertEqual(record["argv"], ["make", "all"])
        self.assertEqual(record["timeout_s"], 3600)
        self.assertIsNotNone(record["started_awake"])
        self.assertRegex(record["deadline_at"] or "", r"^\d{4}-\d\d-\d\dT[\d:]+Z$")
        self.assertGreater(record["deadline_at"] or "", record["created_at"])
        self.assertIsNone(record["ended_at"])
        self.assertEqual(record["worker_pid"], self.world.events("start")[0]["pid"])
        self.assertIs(self.ctx.changed, contract.Changed.YES)

    def test_own_session_without_a_pipe(self) -> None:
        """The worker outlives the caller and keeps its environment."""
        with mock.patch.dict("os.environ", {"CABIN1_WORKER_MARK": "from-parent"}):
            self.start()
        started = self.world.events("start")[0]
        self.assertEqual(started["sid"], started["pid"])
        self.assertNotEqual(started["sid"], os.getsid(0))
        self.assertEqual(started["pipes"], [False, False, False])
        self.assertEqual(started["mark"], "from-parent")

    def test_command_runs_under_the_inner_limit(self) -> None:
        """The inner limit is 60 seconds longer than the deadline."""
        self.start(timeout_s=100)
        started = self.world.events("start")[0]
        self.assertEqual(started["name"], SANDBOX)
        self.assertEqual(
            started["argv"], ["timeout", "--kill-after=10s", "160", "make", "all"]
        )
        self.assertFalse(started["stdin"])

    def test_steps_lock_and_checks(self) -> None:
        """The worker prepares, locks, checks, records, then starts."""
        self.start()
        names = [n for n in self.world.names() if n != "caffeinate"]
        self.assertEqual(
            names,
            ["prepare", "using", "require_ready", "places", "operation"]
            + ["step", "start", "step"],
        )
        self.assertEqual(
            [e["name"] for e in self.world.events("step")], ["record", "start"]
        )
        self.assertEqual(self.world.events("using")[0]["mode"], "job")
        self.assertEqual(self.world.events("using")[0]["wait_s"], 10)
        places = self.world.events("places")[0]
        self.assertEqual(
            (places["names"], places["limit"], places["running"]),
            ([SANDBOX], 3, [SANDBOX]),
        )
        self.assertTrue(self.operation_is_open())

    def test_wait_option(self) -> None:
        """--wait of the command bounds the waiting of its worker."""
        self.ctx = self.context(RUN, wait=0)
        self.start()
        self.assertEqual(self.world.events("using")[0]["wait_s"], 0)

    def test_others_see_the_job_as_active(self) -> None:
        """What is refused beside a job names the job (T-47)."""
        record = self.start()
        holder = self.world.events("using")[0]["holder"]
        self.assertEqual(
            (holder["id"], holder["command"]), (record["id"], RUN.name), holder
        )
        self.assertRegex(holder["deadline"], r"^\d{4}-\d\d-\d\dT[\d:]+Z$")

    def test_long_command_line(self) -> None:
        """The request is not limited by the size of a command line."""
        word = "x" * 3_000_000
        record = self.start(argv=["echo", word])
        self.assertEqual(record["argv"], ["echo", word])

    def test_repairs_become_warnings(self) -> None:
        """What was repaired before the start is reported to the caller."""
        self.world.set(repairs=["A deny rule was put back."])
        self.start()
        self.assertEqual(self.ctx.warnings, ["A deny rule was put back."])

    def test_host_is_kept_awake(self) -> None:
        """caffeinate -i runs while the worker does, and ends with it."""
        record = self.start()
        self.until(lambda: self.world.events("caffeinate"))
        found = self.world.events("caffeinate")[0]
        self.assertEqual(found["argv"], ["-i", "-w", str(record["worker_pid"])])
        self.assertEqual(found["parent"], record["worker_pid"])
        self.world.set(exit=0)
        self.ended(record)
        with self.assertRaises(ProcessLookupError):
            os.kill(found["pid"], 0)

    def test_without_caffeinate(self) -> None:
        """The job runs, and the problem is reported."""
        self.world.caffeinate.unlink()
        record = self.start()
        self.assertEqual(record["state"], "running")
        self.assertIn("awake", " ".join(self.ctx.warnings))

    def test_keep_awake_turned_off(self) -> None:
        """With "keep_awake": false no caffeinate is started (D-14)."""
        config = self.world.state / "config.json"
        config.write_text('{"format": 1, "keep_awake": false}', "utf-8")
        # A missing program would be warned about if it were started.
        self.world.caffeinate.unlink()
        record = self.start()
        self.assertEqual(record["state"], "running")
        self.assertEqual(self.ctx.warnings, [])
        self.world.set(exit=0)
        self.assertEqual(self.ended(record)["state"], "succeeded")

    def test_damaged_configuration_keeps_awake(self) -> None:
        """The host is kept awake, the caller is told, and the job ends well."""
        (self.world.state / "config.json").write_text('{"keep_awake": false', "utf-8")
        record = self.start()
        self.until(lambda: self.world.events("caffeinate"))
        self.assertIn("kept awake", " ".join(self.ctx.warnings))
        self.world.set(exit=0)
        self.assertEqual(self.ended(record)["state"], "succeeded")


class CutOffJobTest(WorkerCase):
    """A job that sbx or a stop cut off, and what is said about its end."""

    def lost_after(self, ending: dict[str, Any], **control: Any) -> None:
        """End a running job this way; expect ``lost`` and one stop."""
        self.world.set(**control)
        record = self.start()
        self.world.set(**ending)
        done = self.ended(record)
        self.assertEqual((done["state"], done["exit_code"]), ("lost", None), done)
        self.assertEqual(self.stops(), 1)

    def test_the_daemon_was_restarted(self) -> None:
        """sbx says that it lost its daemon, although ``ls`` answers again."""
        self.lost_after({"exit": 1}, err="error: context canceled\n")

    def test_the_sandbox_no_longer_runs(self) -> None:
        """A job that was cut off by a stop is not a failed command."""
        self.lost_after({"stopped": True})  # while the job runs

    def test_a_stop_is_marked_before_it(self) -> None:
        """What runs beside the job can see it while the stop is under way."""
        record = self.start(timeout_s=10)
        self.clock.advance(11)
        done = self.ended(record)
        folder = self.jobs_folder()
        self.assertEqual(self.world.events("stop")[0]["marked"], [True], folder)
        self.assertIs(done["stopped"], True)

    def test_no_mark_without_a_stop(self) -> None:
        """A command that failed by itself."""
        record = self.start()
        self.world.set(exit=3)
        self.assertNotIn("stopped", self.ended(record))

    def test_a_full_disk(self) -> None:
        """The record says so, with the space used."""
        self.world.set(err="cp: No space left on device\n")
        record = self.start()
        self.world.set(exit=1)
        done = self.ended(record)
        self.assertEqual(done["state"], "failed")
        self.assertIn("is full: 19.9 of 20.0 GiB", done["message"] or "")


class RefusedStartTest(WorkerCase):
    """What the worker finds under its lock reaches the caller."""

    def test_busy_project(self) -> None:
        """Exit code 5 with what is active, and no job."""
        self.world.set(busy=True)
        error = self.refused(self.start)
        self.assertEqual(error.code, contract.Exit.CONFLICT)
        self.assertEqual(
            error.active, {"id": "other", "command": "install", "deadline": None}
        )
        self.assertIs(error.changed, contract.Changed.NO)
        self.assertIs(self.ctx.changed, contract.Changed.NO)
        self.reap()
        self.assertEqual(worker.jobs(PROJECT, []), [])
        self.assertEqual(self.world.events("start"), [])

    def test_no_place(self) -> None:
        """Exit code 5 from the limit leaves no file behind."""
        self.world.set(full=True)
        error = self.refused(self.start)
        self.assertEqual(error.code, contract.Exit.CONFLICT)
        self.reap()
        folder = self.jobs_folder()
        self.assertEqual(list(folder.iterdir()) if folder.exists() else [], [])

    def test_blocked_host(self) -> None:
        """Exit code 8, and no job."""
        self.world.set(blocked=True)
        error = self.refused(self.start)
        self.assertEqual(error.code, contract.Exit.REFUSED)
        self.assertEqual(error.message, "Global allow rule.")
        self.reap()
        self.assertEqual(worker.jobs(PROJECT, []), [])

    def test_unknown_project(self) -> None:
        """A project that was removed meanwhile gives 4."""
        error = self.refused(
            lambda: worker.start(
                self.ctx,
                "t-none",
                contract.JobKind.RUN,
                timeout_s=5,
                argv=["true"],
            )
        )
        self.assertEqual(error.code, contract.Exit.NOT_FOUND)

    def test_sbx_cannot_start_the_command(self) -> None:
        """The job is recorded as failed; nothing is left to recover."""
        self.world.set(start_fails=True)
        error = self.refused(self.start)
        self.assertEqual(error.code, contract.Exit.PREREQUISITE)
        self.assertIs(error.changed, contract.Changed.YES)
        self.reap()
        [record] = worker.jobs(PROJECT, [])
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["message"], "sbx is not signed in.")
        self.assertFalse(self.operation_is_open())

    def test_worker_killed_after_the_record(self) -> None:
        """The job is lost, and the caller is told where to look."""
        self.world.set(kill_at="record")
        error = self.refused(self.start)
        self.assertEqual(error.code, contract.Exit.CUT_OFF)
        [record] = worker.jobs(PROJECT, [])
        self.assertEqual(record["state"], "lost")
        self.assertEqual(
            error.next, f"cabin1 job --project t-1 --id {record['id']} --json"
        )
        self.assertIs(error.changed, contract.Changed.YES)

    def test_worker_killed_after_the_start(self) -> None:
        """A command that may run is reported as cut off."""
        self.world.set(kill_at="start")
        error = self.refused(self.start)
        self.assertEqual(error.code, contract.Exit.CUT_OFF)
        self.assertEqual(worker.jobs(PROJECT, [])[0]["state"], "lost")
        self.assertTrue(self.operation_is_open())

    def test_worker_dies_before_the_record(self) -> None:
        """Without a record the error is unexpected."""
        self.replace(
            worker, "_command_line", lambda: [sys.executable, "-c", "raise SystemExit"]
        )
        with mock.patch("sys.stderr"):
            error = self.refused(self.start)
        self.assertEqual(error.code, contract.Exit.ERROR)
        self.assertEqual(error.next, "cabin1 job --project t-1 --list --json")

    def test_unknown_task(self) -> None:
        """A task that no module declares is an error before the record."""
        error = self.refused(lambda: self.start_task("missing"))
        self.assertEqual(error.code, contract.Exit.ERROR)
        self.assertIn("missing", error.message)
        self.reap()
        self.assertEqual(worker.jobs(PROJECT, []), [])


class RunEndTest(WorkerCase):
    """How a run job ends."""

    def test_success(self) -> None:
        """Result and output are recorded; nothing has to be stopped."""
        self.world.set(out="built\n", err="note\n")
        record = self.start()
        self.world.set(exit=0)
        done = self.ended(record)
        self.assertEqual((done["state"], done["exit_code"]), ("succeeded", 0))
        self.assertIsNotNone(done["ended_at"])
        self.assertFalse(done["truncated"])
        self.assertEqual(
            worker.output(PROJECT, record["id"], 100), ("built\n", "note\n", False)
        )
        self.assertEqual(self.stops(), 0)
        self.assertFalse(self.operation_is_open())
        left = sorted(p.suffix for p in self.jobs_folder().iterdir())
        self.assertEqual(left, [".json", ".stderr", ".stdout"])
        for path in self.jobs_folder().iterdir():
            if path.suffix != ".json":
                self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_pending_stops_are_settled_after_the_lock(self) -> None:
        """A stop that waited for this job is carried out once it ends."""
        record = self.start()
        self.world.set(exit=0)
        self.ended(record)
        names = self.world.names()
        self.assertLess(names.index("places-released"), names.index("settle"))
        self.assertLess(names.index("released"), names.index("settle"))

    def test_a_failed_settling_is_not_hidden(self) -> None:
        """The job keeps its result and says what went wrong afterwards."""
        self.world.set(settle_fails=True)
        record = self.start()
        self.world.set(exit=0)
        self.ended(record)
        done = self.read(record)
        self.assertEqual(done["state"], "succeeded")
        self.assertIn("The stop failed.", done["message"] or "")

    def test_failure(self) -> None:
        """The exit code of the command is kept."""
        record = self.start()
        self.world.set(exit=3)
        done = self.ended(record)
        self.assertEqual((done["state"], done["exit_code"]), ("failed", 3))
        self.assertEqual(self.stops(), 0)

    def test_sbx_could_not_run_the_command(self) -> None:
        """A status of 125 is named as such."""
        record = self.start()
        self.world.set(exit=125)
        done = self.ended(record)
        self.assertEqual((done["state"], done["exit_code"]), ("failed", 125))
        self.assertIn("sbx", done["message"] or "")

    def test_sbx_fails_during_the_job(self) -> None:
        """A job that sbx cut off is lost; the stop stays pending."""
        self.world.set(out="partial", stop="error")
        record = self.start()
        self.world.set(exit=1, ls_fails=True)
        done = self.ended(record)
        self.assertEqual(done["state"], "lost")
        self.assertEqual(worker.output(PROJECT, record["id"], 100)[0], "partial")
        self.assertEqual(len(self.world.events("pending-stop")), 1)

    def test_sbx_client_killed(self) -> None:
        """Without a status of the command the job is lost, not failed."""
        record = self.start()
        self.world.set(exit=-9)
        done = self.ended(record)
        self.assertEqual((done["state"], done["exit_code"]), ("lost", None))
        self.assertEqual(self.stops(), 1)

    def test_deadline(self) -> None:
        """At the deadline the sandbox is stopped."""
        record = self.start()
        self.clock.advance(3500)
        self.still_running(record)
        self.clock.advance(101)
        done = self.ended(record)
        self.assertEqual(done["state"], "timed_out")
        self.assertIsNone(done["exit_code"])
        self.assertEqual(self.stops(), 1)
        self.assertLess(
            self.world.names().index("stop"), self.world.names().index("end")
        )
        self.assertEqual(self.world.events("pending-stop"), [])
        self.assertFalse(self.operation_is_open())

    def test_inner_limit_after_the_deadline(self) -> None:
        """A late worker still reports the timeout."""
        record = self.start()
        self.world.set(exit=124)
        self.clock.advance(3700)
        self.assertEqual(self.ended(record)["state"], "timed_out")

    def test_stuck_sandbox(self) -> None:
        """A stop that does not finish is reported and stays pending."""
        self.world.set(stop="stuck")
        record = self.start(timeout_s=10)
        self.clock.advance(11)
        done = self.ended(record)
        self.assertEqual(done["state"], "timed_out")
        self.assertIn("daemon restart", done["message"] or "")
        self.assertEqual(len(self.world.events("pending-stop")), 1)
        self.assertEqual(len(self.world.events("end")), 1)

    def test_stop_that_fails(self) -> None:
        """An unreachable sbx leaves a pending stop."""
        self.world.set(stop="error")
        record = self.start(timeout_s=10)
        self.clock.advance(11)
        done = self.ended(record)
        self.assertEqual(done["state"], "timed_out")
        self.assertIn("sbx does not answer.", done["message"] or "")
        self.assertEqual(len(self.world.events("pending-stop")), 1)

    def test_host_sleep_loses_the_job(self) -> None:
        """Sleep does not use up the deadline, but the job is lost."""
        self.world.set(out="so far\n")
        record = self.start()
        self.clock.host_sleep(7200)
        done = self.ended(record)
        self.assertEqual(done["state"], "lost")
        self.assertIn("slept", done["message"] or "")
        self.assertEqual(self.stops(), 1)
        self.assertEqual(worker.output(PROJECT, record["id"], 100)[0], "so far\n")

    def test_host_sleep_with_a_finished_command(self) -> None:
        """A result that arrives after sleep is not trusted."""
        record = self.start()
        self.clock.host_sleep(60)
        self.world.set(exit=0)
        self.assertEqual(self.ended(record)["state"], "lost")

    def test_time_awake_is_not_sleep(self) -> None:
        """Both clocks moving together change nothing."""
        record = self.start()
        for _ in range(5):
            self.clock.advance(100)
            time.sleep(0.1)
        self.still_running(record)

    def test_truncated(self) -> None:
        """Output over the limit is marked."""
        self.world.set(out="x" * 200, limits={"output_bytes": 100})
        record = self.start()
        self.world.set(exit=0)
        self.assertTrue(self.ended(record)["truncated"])


class OutputLimitTest(WorkerCase):
    """The host files of a job never pass ``job_output_max_bytes``."""

    limit = 1000
    BIG = "H" * 600 + "m" * 300_000 + "T" * 600

    def start_big(self, **control: Any) -> contract.JobRecord:
        """Start a job that has written much more than the limit."""
        limits = {"job_output_max_bytes": self.limit}
        self.world.set(limits=limits, **{"out": self.BIG, **control})
        return self.start()

    def stored(self, record: contract.JobRecord, stream: str = "stdout") -> bytes:
        """Return an output file of a job."""
        return (self.jobs_folder() / f"{record['id']}.{stream}").read_bytes()

    def bounded(self, record: contract.JobRecord, stream: str = "stdout") -> None:
        """The file is within the limit and keeps the beginning and the end."""
        content = self.stored(record, stream)
        self.assertLessEqual(len(content), self.limit)
        self.assertGreater(len(content), self.limit - 100)
        self.assertTrue(content.startswith(b"H" * 400), content[:40])
        self.assertTrue(content.endswith(b"T" * 400), content[-40:])
        self.assertIn(b"bytes cut", content)

    def left_over(self) -> list[str]:
        """Return the files of jobs other than records and output."""
        kept = (".json", ".stdout", ".stderr", ".prev")
        return [p.name for p in self.jobs_folder().iterdir() if p.suffix not in kept]

    def test_a_job_past_the_limit_fails_and_is_stopped(self) -> None:
        """The reason and what to do instead are in the message."""
        done = self.ended(self.start_big())
        self.assertEqual((done["state"], done["truncated"]), ("failed", True))
        self.assertIn("job_output_max_bytes", done["message"] or "")
        self.assertIn("stdout", done["message"] or "")
        self.assertIn("file in the sandbox", done["message"] or "")
        self.assertEqual(self.stops(), 1)
        self.bounded(done)
        self.assertEqual(self.left_over(), [])

    def test_each_stream_has_the_limit(self) -> None:
        """stderr is bounded as stdout is."""
        done = self.ended(self.start_big(out="small\n", err=self.BIG))
        self.assertEqual(done["state"], "failed")
        self.assertIn("stderr", done["message"] or "")
        self.assertEqual(self.stored(done), b"small\n")
        self.bounded(done, "stderr")

    def test_output_at_the_limit_is_kept_whole(self) -> None:
        """Only more than the limit is too much."""
        text = "x" * self.limit
        done = self.ended(self.start_big(out=text, err=text, exit=0))
        self.assertEqual((done["state"], done["truncated"]), ("succeeded", False))
        self.assertEqual(self.stored(done), text.encode())
        self.assertEqual(self.stored(done, "stderr"), text.encode())

    def test_succeeded_between_two_polls(self) -> None:
        """What has ended is not ended again, but its file is cut."""
        done = self.ended(self.start_big(exit=0))
        self.assertEqual((done["state"], done["exit_code"]), ("succeeded", 0))
        self.assertTrue(done["truncated"])
        self.assertIn("job_output_max_bytes", done["message"] or "")
        self.assertEqual(self.stops(), 0)
        self.bounded(done)

    def test_timed_out(self) -> None:
        """The deadline gives the state; the file is cut."""
        record = self.start_big(hold=True)
        self.clock.advance(3601)
        self.world.set(hold=False)
        done = self.ended(record)
        self.assertEqual((done["state"], done["truncated"]), ("timed_out", True))
        self.bounded(done)

    def test_cancelled(self) -> None:
        """A cancel gives the state; the file is cut."""
        record = self.start_big(hold=True)
        (self.jobs_folder() / f"{record['id']}.cancel").touch()
        self.world.set(hold=False)
        done = self.ended(record)
        self.assertEqual((done["state"], done["truncated"]), ("cancelled", True))
        self.bounded(done)
        self.assertEqual(self.left_over(), [])

    def test_a_killed_worker(self) -> None:
        """Without its worker the file is bounded already and marked as cut."""
        record = self.start_big(hold=True)
        os.kill(record["worker_pid"] or 0, signal.SIGKILL)
        self.reap()
        done = self.read(record)
        self.assertEqual((done["state"], done["truncated"]), ("lost", True))
        self.bounded(done)

    def test_a_very_small_limit(self) -> None:
        """Without room for a note, the beginning and the end fill the limit."""
        self.limit = 10
        done = self.ended(self.start_big())
        self.assertEqual(done["state"], "failed")
        self.assertEqual(self.stored(done), b"HHHHHTTTTT")


class ExposureTest(WorkerCase):
    """The worker repeats the exposure check every minute."""

    def looked(self, times: int) -> None:
        """Wait until the sandbox was checked this often."""
        self.until(lambda: len(self.world.events("exposed")) >= times)

    def test_exposed_sandbox_is_stopped(self) -> None:
        """Not before a minute has passed, then at once."""
        self.world.set(exposed=["A port is published."])
        record = self.start()
        self.still_running(record)
        self.assertEqual(self.world.events("exposed"), [])
        self.clock.advance(61)
        done = self.ended(record)
        self.assertEqual(done["state"], "failed")
        self.assertIn("A port is published.", done["message"] or "")
        self.assertEqual(self.stops(), 1)
        self.assertEqual(self.world.events("exposed")[0]["name"], SANDBOX)

    def test_check_repeats(self) -> None:
        """A sandbox that is not exposed stays, and is looked at again."""
        record = self.start()
        for count in (1, 2, 3):
            self.clock.advance(61)
            self.looked(count)
        self.still_running(record)
        self.assertEqual(len(self.world.events("exposed")), 3)
        self.assertEqual(self.stops(), 0)

    def test_check_that_cannot_be_made(self) -> None:
        """Without an answer the job does not go on unchecked."""
        self.world.set(exposed="error")
        record = self.start()
        self.clock.advance(61)
        done = self.ended(record)
        self.assertEqual(done["state"], "lost")
        self.assertIn("sbx does not answer.", done["message"] or "")
        self.assertEqual(self.stops(), 1)

    def test_unexpected_error_of_the_worker(self) -> None:
        """The sandbox is stopped and the record is left for recovery."""
        self.world.set(exposed="bug")
        record = self.start()
        self.clock.advance(61)
        done = self.ended(record)
        self.assertEqual(done["state"], "lost")
        self.assertIn("RuntimeError", done["message"] or "")
        self.assertEqual(self.stops(), 1)
        self.assertTrue(self.operation_is_open())


class CancelTest(WorkerCase):
    """``cancel`` for ``stop``."""

    def test_cancel(self) -> None:
        """The job is recorded as cancelled when cancel returns."""
        record = self.start()
        self.assertEqual(worker.cancel(PROJECT), [record["id"]])
        self.assertEqual(self.read(record)["state"], "cancelled")
        self.assertEqual(self.stops(), 1)
        self.reap()
        left = [p.suffix for p in self.jobs_folder().iterdir()]
        self.assertNotIn(".cancel", left)

    def test_nothing_to_cancel(self) -> None:
        """No job, an ended job and a lost job are not cancelled."""
        self.assertEqual(worker.cancel(PROJECT), [])
        record = self.start()
        self.world.set(exit=0)
        self.ended(record)
        self.assertEqual(worker.cancel(PROJECT), [])
        self.assertEqual(self.stops(), 0)

    def test_cancel_of_a_task(self) -> None:
        """Work of other kinds is cancelled too."""
        record = self.start_task("until-stopped")
        self.until(lambda: self.world.events("task-waits"))
        self.assertEqual(worker.cancel(PROJECT), [record["id"]])
        self.assertEqual(self.ended(record)["state"], "cancelled")


class ReadTest(WorkerCase):
    """``job``, ``jobs``, ``wait`` and ``output``."""

    def test_killed_worker(self) -> None:
        """The job is lost, its output readable, and reading changes nothing."""
        self.world.set(out="partial\n")
        record = self.start()
        os.kill(record["worker_pid"] or 0, signal.SIGKILL)
        self.reap()
        path = self.jobs_folder() / f"{record['id']}.json"
        before = path.read_bytes()
        done = self.read(record)
        self.assertEqual(done["state"], "lost")
        self.assertTrue(done["message"])
        self.assertEqual(worker.output(PROJECT, record["id"], 100)[0], "partial\n")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(worker.cancel(PROJECT), [])

    def test_caffeinate_ends_with_a_killed_worker(self) -> None:
        """caffeinate is bound to the worker, also without its cleanup."""
        record = self.start()
        self.until(lambda: self.world.events("caffeinate"))
        self.assertIn(
            str(record["worker_pid"]), self.world.events("caffeinate")[0]["argv"]
        )

    def test_jobs_are_oldest_first(self) -> None:
        """All jobs of a project."""
        first = self.start()
        self.world.set(exit=0)
        self.ended(first)
        self.clock.advance(5)
        self.world.set(exit=None)
        second = self.start()
        found = worker.jobs(PROJECT, [])
        self.assertEqual([r["id"] for r in found], [first["id"], second["id"]])
        self.assertEqual([r["state"] for r in found], ["succeeded", "running"])

    def test_unknown_job(self) -> None:
        """None for job, exit code 4 for wait."""
        self.assertIsNone(worker.job(PROJECT, "no-such-job", []))
        self.assertEqual(worker.jobs(PROJECT, []), [])
        error = self.refused(lambda: worker.wait(PROJECT, "no-such-job", 0))
        self.assertEqual(error.code, contract.Exit.NOT_FOUND)

    def test_wait_ends_after_its_time(self) -> None:
        """A running job is returned as running."""
        record = self.start()
        began = time.monotonic()
        found = worker.wait(PROJECT, record["id"], 1)
        self.assertEqual(found["state"], "running")
        self.assertGreaterEqual(time.monotonic() - began, 0.9)
        self.assertLess(time.monotonic() - began, 10)

    def _output_files(self, stdout: bytes) -> str:
        self.jobs_folder().mkdir(parents=True)
        (self.jobs_folder() / "j1.stdout").write_bytes(stdout)
        return "j1"

    def test_output_keeps_beginning_and_end(self) -> None:
        """Long output is cut in the middle and cleaned."""
        item = self._output_files(b"\x1bbegin" + b"-" * 5_000_000 + b"end\x07")
        out, err, cut = worker.output(PROJECT, item, 20)
        self.assertTrue(cut)
        self.assertEqual(err, "")
        self.assertTrue(out.startswith("begin----\n"), out)
        self.assertTrue(out.endswith("------end"), out)
        self.assertIn("bytes cut", out)

    def test_output_of_a_job_without_output(self) -> None:
        """Missing and empty files are empty output."""
        self.assertEqual(worker.output(PROJECT, "j1", 20), ("", "", False))
        item = self._output_files(b"")
        self.assertEqual(worker.output(PROJECT, item, 20), ("", "", False))


class RecoveryPointTest(WorkerCase):
    """A recovery point when a ``run`` job ends (design 10 "When", D-15)."""

    def finished(self, code: int = 0) -> contract.JobRecord:
        """Run a job to its end."""
        record = self.start()
        self.world.set(exit=code)
        self.ended(record)
        return self.read(record)

    def test_once_after_the_project_is_free(self) -> None:
        """After the lock, the place and the pending stop."""
        self.assertEqual(self.finished()["state"], "succeeded")
        points = self.world.events("recovery-point")
        self.assertEqual([p["project"] for p in points], [PROJECT])
        names = self.world.names()
        for earlier in ("places-released", "released", "settle"):
            self.assertLess(names.index(earlier), names.index("recovery-point"))

    def test_after_a_failed_job(self) -> None:
        """Also then; the job keeps its result."""
        done = self.finished(3)
        self.assertEqual((done["state"], done["exit_code"]), ("failed", 3))
        self.assertEqual(len(self.world.events("recovery-point")), 1)

    def test_its_warnings_are_kept(self) -> None:
        """The job record is where they can still be told."""
        self.world.set(recovery_warns=True)
        done = self.finished()
        self.assertEqual((done["state"], done["exit_code"]), ("succeeded", 0))
        self.assertIn(
            "No recovery point was made: a test.", done["data"].get("warnings", [])
        )

    def test_not_after_a_cancelled_job(self) -> None:
        """``stop`` cancels; starting the sandbox again would undo that."""
        record = self.start()
        worker.cancel(PROJECT)
        self.reap()
        self.assertEqual(self.read(record)["state"], "cancelled")
        self.assertEqual(self.world.events("recovery-point"), [])

    def not_after_a_check(self, answer: object) -> None:
        """A job that the repeated check ends gets no recovery point."""
        self.world.set(exposed=answer)
        record = self.start()
        self.clock.advance(61)
        self.ended(record)
        self.assertEqual(self.stops(), 1)
        self.assertEqual(self.world.events("recovery-point"), [])

    def test_not_after_an_exposed_sandbox(self) -> None:
        """What was stopped for that is not started again on its own."""
        self.not_after_a_check(["A port is published."])

    def test_not_after_a_check_that_cannot_be_made(self) -> None:
        """Nor what could not be checked."""
        self.not_after_a_check("error")

    def test_after_an_install_job(self) -> None:
        """An install is a job as well (design 10 "When", D-15)."""
        self.ctx = self.context(WORK)
        record = worker.start(
            self.ctx,
            PROJECT,
            contract.JobKind.INSTALL,
            timeout_s=3600,
            task="good",
            data={"wanted": 1},
        )
        done = self.ended(record)
        self.assertEqual(done["state"], "succeeded")
        points = self.world.events("recovery-point")
        self.assertEqual([p["project"] for p in points], [PROJECT])
        self.assertLess(
            self.world.names().index("released"),
            self.world.names().index("recovery-point"),
        )

    def test_not_after_another_kind_of_job(self) -> None:
        """A backup job must not lead to the next one."""
        self.ended(self.start_task("good"))
        self.assertEqual(self.world.events("recovery-point"), [])


class TaskTest(WorkerCase):
    """Jobs of other kinds run through ``TASKS``."""

    def test_task_runs_under_the_lock(self) -> None:
        """The task gets context and record; its data is kept."""
        record = self.start_task("good")
        done = self.ended(record)
        self.assertEqual((done["state"], done["exit_code"]), ("succeeded", 0))
        self.assertEqual((done["kind"], done["task"]), ("backup", "good"))
        self.assertEqual(done["data"]["made"], 2)
        warned = done["data"].get("warnings", []) + self.ctx.warnings
        self.assertIn("The task warns.", warned)
        self.assertEqual(self.world.events("using")[0]["mode"], "exclusive")
        self.assertEqual([e["name"] for e in self.world.events("step")], ["one"])
        self.assertEqual(self.world.events("places"), [])
        self.assertEqual(self.world.events("operation"), [])
        self.assertEqual(self.world.events("start"), [])

    def test_exit_code(self) -> None:
        """A task that returns another code has failed."""
        done = self.ended(self.start_task("three"))
        self.assertEqual((done["state"], done["exit_code"]), ("failed", 3))

    def test_error_of_a_task(self) -> None:
        """The waiting command gets every error field."""
        done = self.ended(self.start_task("refused"))
        self.assertEqual((done["state"], done["exit_code"]), ("failed", 10))
        self.assertEqual(done["message"], "The registry is unavailable.")
        self.assertEqual(
            done["data"]["error"],
            {
                "code": 10,
                "message": "The registry is unavailable.",
                "next": "cabin1 install --project t-1",
                "retryable": True,
                "retry_after_s": 30,
                "changed": "yes",
                "active": None,
                "data": {},
            },
        )

    def test_unexpected_error_of_a_task(self) -> None:
        """It is reported, not swallowed."""
        done = self.ended(self.start_task("crash"))
        self.assertEqual((done["state"], done["exit_code"]), ("failed", 1))
        self.assertIn("RuntimeError: boom", done["message"] or "")

    def test_deadline_of_a_task(self) -> None:
        """The sandbox is stopped and the job has timed out."""
        record = self.start_task("until-stopped", timeout_s=10)
        self.until(lambda: self.world.events("task-waits"))
        self.clock.advance(11)
        self.assertEqual(self.ended(record)["state"], "timed_out")
        self.assertEqual(self.stops(), 1)

    def test_task_that_does_not_return(self) -> None:
        """The job still ends."""
        self.world.set(limits={"stop_timeout_s": 1})
        record = self.start_task("deaf", timeout_s=10)
        self.until(lambda: self.world.events("task-waits"))
        self.clock.advance(11)
        done = self.ended(record)
        self.assertEqual(done["state"], "timed_out")
        self.assertEqual(done["data"], {"wanted": 1})

    def test_host_sleep_during_a_task(self) -> None:
        """Every job that was running during sleep is lost."""
        record = self.start_task("until-stopped")
        self.until(lambda: self.world.events("task-waits"))
        self.clock.host_sleep(600)
        self.assertEqual(self.ended(record)["state"], "lost")
        self.assertEqual(self.stops(), 1)


class RealProcessTest(unittest.TestCase):
    """The worker as cabin1 starts it, without any replaced module in it."""

    def test_answers_and_imports_nothing_from_the_caller_folder(self) -> None:
        """An unknown command is refused by the worker itself."""
        host = kit_env.Env()
        self.addCleanup(host.close)
        (host.tmp / "json.py").write_text("raise SystemExit(5)\n", "utf-8")
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(host.tmp)
        command = dataclasses.replace(RUN, name="no-such-command")
        ctx = contract.Context(command, {"project": PROJECT, "wait": None})
        with mock.patch.dict("os.environ", host.environ(), clear=True):
            with mock.patch.object(contract, "state_root", lambda: host.state):
                with self.assertRaises(contract.CabinError) as caught:
                    worker.start(
                        ctx,
                        PROJECT,
                        contract.JobKind.RUN,
                        timeout_s=5,
                        argv=["true"],
                    )
        self.assertIn("no-such-command", caught.exception.message)
        self.assertEqual(caught.exception.next, contract.ASK_OWNER)
        for process in getattr(worker, "_STARTED"):
            process.wait(timeout=30)
        getattr(worker, "_STARTED").clear()

    def test_caffeinate_of_the_product(self) -> None:
        """The system's caffeinate, by its full path."""
        self.assertEqual(getattr(worker, "CAFFEINATE", None), "/usr/bin/caffeinate")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        sys.exit(as_worker(Path(sys.argv[2]), sys.argv[3:]))
    unittest.main()
