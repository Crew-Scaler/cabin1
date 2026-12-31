"""Worker processes, deadlines, exposure checks, keeping the host awake (C4).

The worker is started with ``subprocess.Popen`` and ``sys.executable``, in its
own process session, with no pipe to the caller and the environment of its
parent; its ``sbx`` calls go through ``sbx.Sbx``. It holds the lock of its work,
calls ``ctx.step`` for the steps of its command, and runs ``run`` jobs itself and
other kinds through ``TASKS``.

The caller must not hold the project: the worker settles, locks and checks
itself. What it finds before the job runs is handed back through an unnamed
temporary file, so that ``start`` raises the worker's own error. For a task,
the worker puts the fields of its error into ``data["error"]`` of the job
record, and warnings that came after the start into ``data["warnings"]``.

The output of a ``run`` job goes through ``joboutput``, which bounds its files.
A job whose output passes the limit is ended as ``failed``.

The files beside a job record are described in ``jobrecords``, whose ``job``,
``jobs`` and ``cancel`` are offered here as well.
"""

from __future__ import annotations

import contextlib
import json
import mmap
import os
import subprocess  # nosec B404  # starts the worker and caffeinate
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, cast

from cabin1 import (
    contract,
    defaults,
    execute,
    joboutput,
    jobrecords,
    locks,
    operations,
    recovery,
    sbx,
    state,
)

CAFFEINATE = "/usr/bin/caffeinate"
# A normal clock that moves this much further than the time awake, between two
# looks of the worker, means that the host slept.
_SLEEP_TOLERANCE_S = 5.0
_REPORT = "cabin1-worker "
# How much of the end of each output is read to say why a job failed.
_TAIL_BYTES = 65536
_BOOT = (
    "import sys\n"
    "sys.path.insert(0, sys.argv.pop(1))\n"
    "from cabin1 import worker\n"
    "sys.exit(worker.main([sys.stdin.read()]))\n"
)
# Kept until they ended, so that a worker that outlives its caller's interest
# is still reaped.
_STARTED: list[subprocess.Popen[bytes]] = []

Task = Callable[[contract.Context, contract.JobRecord], int]

job = jobrecords.job
jobs = jobrecords.jobs
cancel = jobrecords.cancel


def _command_line() -> list[str]:
    """Return how the worker is started; ``-P`` keeps the caller's folder out."""
    lib = str(Path(__file__).resolve().parents[1])
    return [sys.executable, "-P", "-c", _BOOT, lib]


def _time_in(seconds: int) -> str:
    """Return the time that many seconds from now, as records show it."""
    moment = datetime.fromtimestamp(contract.clock().now() + seconds, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Errors between worker and caller ---------------------------------------


def _as_data(error: contract.CabinError, changed: contract.Changed) -> dict[str, Any]:
    order = list(contract.Changed)  # an error raises what is known, never lowers
    changed = max(changed, error.changed or contract.Changed.NO, key=order.index)
    return {
        "code": int(error.code),
        "message": error.message,
        "next": error.next,
        "retryable": error.retryable,
        "retry_after_s": error.retry_after_s,
        "changed": changed.value,
        "active": error.active,
        "data": error.data,
    }


def _from_data(fields: Mapping[str, Any]) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit(fields["code"]),
        fields["message"],
        next=fields["next"],
        retryable=fields["retryable"],
        retry_after_s=fields["retry_after_s"],
        changed=contract.Changed(fields["changed"]),
        active=fields["active"],
        data=fields["data"],
    )


def _as_error(error: BaseException, project: str) -> contract.CabinError:
    """Return a ``CabinError`` for anything that was raised."""
    if isinstance(error, contract.CabinError):
        return error
    text = f"{type(error).__name__}: {error}"[:500]
    return contract.CabinError(
        contract.Exit.ERROR,
        f"Unexpected cabin1 error: {text}",
        next=f"cabin1 repair --project {project} --json",
    )


# --- The caller's side ------------------------------------------------------


def _answer(
    process: subprocess.Popen[bytes], report: BinaryIO
) -> dict[str, Any] | None:
    """Wait for the report of a worker; None if it ended without one."""
    while True:
        ended = process.poll() is not None
        size = os.fstat(report.fileno()).st_size
        text = os.pread(report.fileno(), size, 0).decode("utf-8", "replace")
        complete = text.split("\n")[:-1]
        reports = [line for line in complete if line.startswith(_REPORT)]
        if reports or ended:
            # Whatever else the worker printed, such as why it failed, is shown.
            noise = [n for n in text.split("\n") if n and not n.startswith(_REPORT)]
            sys.stderr.write("".join(f"{contract.clean_text(n)}\n" for n in noise))
            if not reports:
                return None
            found: dict[str, Any] = json.loads(reports[0][len(_REPORT) :])
            return found
        contract.clock().sleep(0.02)


def _ended_without_report(
    ctx: contract.Context, project: str, job_id: str
) -> contract.CabinError:
    if job(project, job_id, ctx.warnings) is None:
        return contract.CabinError(
            contract.Exit.ERROR,
            "The worker ended before it recorded the job.",
            next=f"cabin1 job --project {project} --list --json",
            changed=contract.Changed.UNKNOWN,
        )
    return contract.CabinError(
        contract.Exit.CUT_OFF,
        "The worker ended while it started the job.",
        next=f"cabin1 job --project {project} --id {job_id} --json",
        changed=contract.Changed.YES,
    )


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
    job_id = contract.new_id()
    request = {
        "command": [ctx.command.name, ctx.command.flag],
        "args": dict(ctx.args),
        "id": job_id,
        "project": project,
        "kind": kind.value,
        "timeout_s": timeout_s,
        "argv": list(argv),
        "task": task,
        "data": dict(data or {}),
    }
    _STARTED[:] = [process for process in _STARTED if process.poll() is None]
    with tempfile.TemporaryFile() as given, tempfile.TemporaryFile() as report:
        # A file, not an argument: any size fits, and ps does not show it.
        given.write(json.dumps(request).encode())
        given.seek(0)
        # pylint: disable-next=consider-using-with  # goes on without the caller
        process = subprocess.Popen(  # nosec B603  # this release's own worker
            _command_line(),
            stdin=given,
            stdout=report,
            stderr=report,
            cwd="/",
            start_new_session=True,
        )
        _STARTED.append(process)
        try:
            answer = _answer(process, report)
        except BaseException:
            ctx.changing()  # the worker goes on
            raise
    if answer is None:
        raise _ended_without_report(ctx, project, job_id)
    ctx.warnings.extend(answer["warnings"])
    if answer["error"]:
        raise _from_data(answer["error"])
    ctx.did_change()
    record = job(project, job_id, ctx.warnings)
    if record is None:
        raise _ended_without_report(ctx, project, job_id)
    return record


def wait(
    project: str, job_id: str, wait_s: float, warnings: list[str] | None = None
) -> contract.JobRecord:
    """Wait until the job ends or ``wait_s`` seconds pass."""
    notes: list[str] = []
    end = contract.Deadline.after(wait_s)
    try:
        while True:
            record = job(project, job_id, notes)
            if record is None:
                raise contract.CabinError(
                    contract.Exit.NOT_FOUND,
                    f"Project {project} has no job {job_id}.",
                    next=f"cabin1 job --project {project} --list --json",
                )
            if record["state"] != contract.JobState.RUNNING.value or end.expired():
                return record
            contract.clock().sleep(min(jobrecords.POLL_S, end.remaining()))
    finally:
        if warnings is not None:
            warnings.extend(notes)
        else:
            sys.stderr.write("".join(f"{note}\n" for note in notes))


def _read_output(path: Path, limit: int) -> tuple[str, bool]:
    """Read one output file without loading all of a large one."""
    try:
        handle = open(path, "rb")  # pylint: disable=consider-using-with
    except FileNotFoundError:
        return "", False
    with handle:
        if os.fstat(handle.fileno()).st_size <= limit:
            return contract.cap_output(handle.read(limit), limit)
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as view:
            # cap_output only takes the length and slices, which a map has.
            return contract.cap_output(cast(bytes, view), limit)


def output(project: str, job_id: str, limit: int) -> tuple[str, str, bool]:
    """Return stdout, stderr and whether something was cut."""
    paths = contract.paths()
    out, out_cut = _read_output(paths.job_output(project, job_id, "stdout"), limit)
    err, err_cut = _read_output(paths.job_output(project, job_id, "stderr"), limit)
    return out, err, out_cut or err_cut


# --- Inside the worker ------------------------------------------------------


@dataclass(frozen=True)
class _End:
    """How a job ended, and whether its sandbox has to be stopped for it."""

    state: contract.JobState
    message: str | None = None
    exit_code: int | None = None
    stop: bool = False


def _drift() -> float:
    """Return how far the normal clock is ahead of the time awake."""
    while True:
        before = contract.clock().awake()
        now = contract.clock().now()
        after = contract.clock().awake()
        if after - before < 1:  # read again if the reading itself was held up
            return now - after


# pylint: disable-next=too-few-public-methods
class _SleepWatch:
    """Notice host sleep: only the normal clock moves during it."""

    def __init__(self) -> None:
        self.drift = _drift()

    def slept(self) -> bool:
        """Tell whether the host slept since the last look."""
        previous, self.drift = self.drift, _drift()
        return self.drift - previous > _SLEEP_TOLERANCE_S


class _TaskWork:
    """A task in its own thread, watched like an ``sbx exec`` session."""

    def __init__(
        self,
        task: Task,
        ctx: contract.Context,
        record: contract.JobRecord,
        grace_s: float,
    ) -> None:
        self.code = 0
        self.error: BaseException | None = None
        self.grace_s = grace_s
        self.thread = threading.Thread(
            target=self._run, args=(task, ctx, record), daemon=True
        )
        self.thread.start()

    def _run(
        self, task: Task, ctx: contract.Context, record: contract.JobRecord
    ) -> None:
        try:
            self.code = int(task(ctx, record))
        except BaseException as error:  # pylint: disable=broad-exception-caught
            self.error = error  # reported by the worker in the job record

    def wait(self, timeout_s: float | None) -> int | None:
        """Return the exit code, or None if the task still runs."""
        self.thread.join(timeout_s)
        if self.thread.is_alive():
            return None
        if isinstance(self.error, contract.CabinError):
            return int(self.error.code)
        return int(contract.Exit.ERROR) if self.error else self.code

    def end(self) -> None:
        """Give the task time to notice that its sandbox stopped."""
        self.thread.join(self.grace_s)


@contextlib.contextmanager
def _awake(ctx: contract.Context) -> Iterator[None]:
    """Keep the host from sleeping when idle (D-14) until the block ends.

    The owner can turn this off. With ``-w`` caffeinate also ends when the
    worker is killed.
    """
    if not state.keep_awake(ctx.warnings):
        yield
        return
    try:
        # pylint: disable-next=consider-using-with  # ended below
        helper = subprocess.Popen(  # nosec B603  # fixed command line
            [CAFFEINATE, "-i", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        ctx.warn(f"cabin1 could not keep the host awake: {error.strerror}.")
        yield
        return
    try:
        yield
    finally:
        helper.terminate()
        try:
            helper.wait(timeout=10)
        except subprocess.TimeoutExpired:
            helper.kill()
            helper.wait(timeout=10)


def _find_task(name: str | None) -> Task:
    for tasks in contract.declared("TASKS"):
        if name in tasks:
            found: Task = tasks[name]
            return found
    raise contract.CabinError(
        contract.Exit.ERROR,
        f"No module declares the task {name}.",
        next=contract.ASK_OWNER,
    )


def _find_command(name: str, flag: str | None) -> contract.Command:
    registry = contract.discover()
    try:
        return registry.get(name, flag)
    except KeyError:
        reason = " ".join(registry.errors[:1])
        raise contract.CabinError(
            contract.Exit.ERROR,
            f"The worker does not know the command {name}. {reason}".strip(),
            next=contract.ASK_OWNER,
        ) from None


# pylint: disable-next=too-many-instance-attributes  # one job and its report
class _Worker:
    """The one job of a worker process."""

    def __init__(self, request: Mapping[str, Any]) -> None:
        self.request = request
        self.project: str = request["project"]
        self.kind = contract.JobKind(request["kind"])
        self.path = contract.paths().job(self.project, request["id"])
        self.reported = False
        self.warned = 0  # warnings that the report carried
        self.sandbox = ""
        self.unchecked = False  # the repeated check ended the job
        self.ctx: contract.Context
        self.limits: contract.Limits
        self.client: sbx.Sbx
        self.record: contract.JobRecord
        self.output: joboutput.Output | None = None  # of a ``run`` job

    # --- Report -------------------------------------------------------------

    def report(self, error: contract.CabinError | None = None) -> None:
        """Tell the caller, once, that the job runs or why it does not."""
        if self.reported:
            return
        ctx = getattr(self, "ctx", None)
        warnings = ctx.warnings if ctx else []
        changed = ctx.changed if ctx else contract.Changed.NO
        answer = {
            "warnings": warnings,
            "error": _as_data(error, changed) if error else None,
        }
        os.write(1, f"\n{_REPORT}{json.dumps(answer)}\n".encode())
        self.reported, self.warned = True, len(warnings)
        # The caller is gone from here on.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)

    # --- Start --------------------------------------------------------------

    def run(self) -> None:
        """Take the project, carry out the job and settle what is due."""
        name, flag = self.request["command"]
        command = _find_command(name, flag)
        self.ctx = ctx = contract.Context(command, self.request["args"])
        self.limits = state.load_limits()
        self.client = sbx.Sbx(self.limits)
        task = None
        if self.kind is not contract.JobKind.RUN:
            task = _find_task(self.request["task"])
        wait_s = ctx.args.get("wait")
        wait_s = self.limits.lock_wait_s if wait_s is None else wait_s
        with _awake(ctx):
            if command.uses_sandbox:
                ctx.warnings.extend(recovery.prepare(ctx, self.project, wait_s))
            # What others see as ``active`` while they wait (exit code 5).
            holder = contract.Active(
                id=self.request["id"],
                command=command.label,
                deadline=_time_in(self.request["timeout_s"]),
            )
            with operations.using(
                ctx, self.project, command.lock, wait_s, holder=holder
            ):
                self._work(task, wait_s)
            self._settle(wait_s)
            if self.kind in (contract.JobKind.RUN, contract.JobKind.INSTALL):
                self._recovery_point()

    def _work(self, task: Task | None, wait_s: float) -> None:
        """Under the project lock: check, then run the job."""
        ctx = self.ctx
        was_running = False
        project = state.load_project(self.project, ctx.warnings)
        if project is None:
            raise contract.CabinError(
                contract.Exit.NOT_FOUND,
                f"There is no project {self.project}.",
                next=contract.ASK_OWNER,
            )
        self.sandbox = project["sandbox"]
        if ctx.command.uses_sandbox:
            was_running = recovery.is_running(self.project)
            defaults.require_ready(ctx, self.project)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A task reserves its own places, if it needs any.
        place = (
            contextlib.nullcontext()
            if task
            else locks.places(
                [self.sandbox], self.limits.max_running, self._running, wait_s
            )
        )
        with place, locks.file_lock(jobrecords.side_file(self.path, ".lock")) as held:
            if not held:
                raise RuntimeError(f"job {self.request['id']} has a worker already")
            if task is None:
                recovery.start_checked(ctx, self.project, was_running)
                self._run_command(project["sandbox_id"])
            else:
                self._run_task(task, project["sandbox_id"])

    def _running(self) -> list[str]:
        return [box.name for box in self.client.ls() if box.status != "stopped"]

    def _new_record(self, sandbox_id: str | None) -> contract.Deadline:
        """Record the job as running and return its deadline."""
        request = self.request
        timeout_s: int = request["timeout_s"]
        deadline = contract.Deadline.after(timeout_s)
        self.record = contract.JobRecord(
            format=contract.FORMAT,
            id=request["id"],
            project=self.project,
            sandbox_id=sandbox_id,
            kind=self.kind.value,
            state=contract.JobState.RUNNING.value,
            argv=request["argv"],
            task=request["task"],
            data=request["data"],
            created_at=contract.timestamp(),
            ended_at=None,
            timeout_s=timeout_s,
            started_awake=deadline.at - timeout_s,
            deadline_at=_time_in(timeout_s),
            worker_pid=os.getpid(),
            exit_code=None,
            truncated=False,
            message=None,
        )
        state.write_record(self.path, self.record)
        self.ctx.did_change()
        return deadline

    def _output(self, stream: str) -> Path:
        return contract.paths().job_output(self.project, self.request["id"], stream)

    def _run_command(self, sandbox_id: str | None) -> None:
        """Carry out a ``run`` job in an ``sbx exec`` session."""
        failure = None
        with operations.operation(
            self.ctx, self.project, self.sandbox, sandbox_id
        ) as operation:
            operation.note(job=self.request["id"])
            watch = _SleepWatch()
            deadline = self._new_record(sandbox_id)
            operation.step("record")
            command = contract.inside(
                self.request["argv"],
                self.request["timeout_s"] + self.limits.job_inner_grace_s,
                self.limits.inner_kill_after_s,
            )
            self.output = joboutput.Output(
                [self._output("stdout"), self._output("stderr")],
                self.limits.job_output_max_bytes,
                jobrecords.side_file(self.path, ".cut"),
            )
            out, err = self.output.writers
            try:
                session = self.client.start(
                    self.sandbox, command, stdin=None, stdout=out, stderr=err
                )
            except contract.CabinError as error:
                failure = error  # nothing runs, so nothing is left to recover
                self._write_end(_End(contract.JobState.FAILED, error.message))
            else:
                self._supervise(
                    session, watch, deadline, lambda: operation.step("start")
                )
        if failure:
            raise failure

    def _run_task(self, task: Task, sandbox_id: str | None) -> None:
        """Carry out a job of another kind through its task."""
        watch = _SleepWatch()
        deadline = self._new_record(sandbox_id)
        given = dict(self.record["data"])
        # The task may change its data; a task that never returns keeps changing.
        work = _TaskWork(task, self.ctx, self.record, self.limits.stop_timeout_s)
        self._supervise(work, watch, deadline, lambda: None, given)

    # --- While it runs ------------------------------------------------------

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _supervise(
        self,
        work: sbx.Session,
        watch: _SleepWatch,
        deadline: contract.Deadline,
        started: Callable[[], None],
        given: Mapping[str, Any] | None = None,
    ) -> None:
        """Report the start, watch the work and record how it ended."""
        try:
            if self.output:
                self.output.started()
            started()
            self.report()
            self._close(work, self._watch(work, watch, deadline), given)
        except BaseException as error:
            # The work must not go on unwatched. What is left is for recovery.
            message = _as_error(error, self.project).message
            self._close(work, _End(contract.JobState.LOST, message, stop=True), given)
            raise

    def _watch(
        self, work: sbx.Session, watch: _SleepWatch, deadline: contract.Deadline
    ) -> _End:
        """Look at the work until it ends or has to be ended."""
        check = contract.Deadline.after(self.limits.check_interval_s)
        while True:
            code = work.wait(jobrecords.POLL_S)
            if watch.slept():
                return _End(
                    contract.JobState.LOST,
                    "The host slept while the job ran.",
                    stop=True,
                )
            asked = self._asked()
            if asked:
                return asked
            if code is not None:
                return self._finished(work, code, deadline)
            if deadline.expired():
                return _End(
                    contract.JobState.TIMED_OUT,
                    "The job reached its deadline.",
                    stop=True,
                )
            end = self._output_failed()
            if end:
                return end
            if check.expired():
                end = self._exposure()
                if end:
                    return end
                check = contract.Deadline.after(self.limits.check_interval_s)

    def _asked(self) -> _End | None:
        """End a job that another command asks to end, by a side file."""
        if jobrecords.side_file(self.path, ".cancel").exists():
            return _End(
                contract.JobState.CANCELLED, "The job was cancelled.", stop=True
            )
        if jobrecords.side_file(self.path, ".lost").exists():
            # The one who saw it stops the sandbox; this holds if that fails.
            reason = "The sandbox did not answer."
            execute.record_pending_stop(self.project, reason)
            return _End(contract.JobState.LOST, reason)
        return None

    def _finished(
        self, work: sbx.Session, code: int, deadline: contract.Deadline
    ) -> _End:
        """Say what the exit code of work that ended by itself means."""
        if code == 0:
            return _End(contract.JobState.SUCCEEDED, exit_code=code)
        message: str | None = None
        if isinstance(work, _TaskWork):
            if work.error:
                message = _as_error(work.error, self.project).message
            return _End(contract.JobState.FAILED, message, code)
        if code < 0:  # the sbx client was killed: the command has no status
            return _End(
                contract.JobState.LOST, "sbx exec ended without a status.", stop=True
            )
        if self.output:
            self.output.close()  # the session has ended, so the files are complete
        # 124 and 137 are what the inner limit gives.
        if deadline.expired() and code in (124, 137):
            return _End(
                contract.JobState.TIMED_OUT, "The job reached its deadline.", stop=True
            )
        lost = self._cut_off(code)
        if lost:
            return _End(contract.JobState.LOST, lost, stop=True)
        if code == 125:
            message = "sbx could not run the command."
        else:
            said = self._tail("stdout") + self._tail("stderr")
            message = execute.disk_full(self.client, self.sandbox, said)
        return _End(contract.JobState.FAILED, message, code)

    def _tail(self, stream: str) -> bytes:
        """Return the end of one output file."""
        try:
            with open(self._output(stream), "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                handle.seek(max(0, size - _TAIL_BYTES))
                return handle.read(_TAIL_BYTES)
        except FileNotFoundError:
            return b""

    def _cut_off(self, code: int) -> str | None:
        """Say why a failed command was cut off, if it was (design 11).

        sbx starts its daemon when a command needs it, so that it answers now
        does not mean that it did not fail: what ``exec`` looks for counts too. A
        sandbox stays up for a while after its last session, so one that does not
        run right after a command was stopped.
        """
        if sbx.lost(code, self._tail("stderr")):
            return "sbx failed while the job ran."
        try:
            entry = operations.sandbox_entry(self.client, self.sandbox)
        except contract.CabinError as error:
            return f"sbx failed while the job ran: {error.message}"
        if entry is None or entry.status != "running":
            return "The sandbox was stopped or lost while the job ran."
        return None

    def _passed(self, stream: str) -> str:
        """Say which stream was too long for the host."""
        limit = self.limits.job_output_max_bytes
        return f"its {stream} passed job_output_max_bytes ({limit} bytes)"

    def _unwritten(self) -> str | None:
        """Say why output could not be written, if it could not."""
        if self.output is None or self.output.error is None:
            return None
        return f"The output of the job could not be written: {self.output.error}"

    def _output_failed(self) -> _End | None:
        """End a job whose output is too long or cannot be written."""
        message = self._unwritten()
        if self.output and self.output.cut:
            message = message or (
                f"The job was ended because {self._passed(self.output.cut)}; "
                "redirect the output to a file in the sandbox."
            )
        if message is None:
            return None
        return _End(contract.JobState.FAILED, message, stop=True)

    def _exposure(self) -> _End | None:
        """Repeat the exposure check; work that cannot be checked is ended."""
        try:
            findings = defaults.exposed(self.ctx, self.sandbox)
        except contract.CabinError as error:
            self.unchecked = True
            return _End(
                contract.JobState.LOST,
                f"The sandbox could not be checked: {error.message}",
                stop=True,
            )
        if not findings:
            return None
        self.unchecked = True
        reasons = " ".join(finding.message for finding in findings)
        return _End(
            contract.JobState.FAILED, f"The sandbox was exposed: {reasons}", stop=True
        )

    # --- End ----------------------------------------------------------------

    def _stop_sandbox(self, reason: str) -> str | None:
        """Stop the sandbox; if that fails, leave the stop pending and say why."""
        try:
            if recovery.stop_sandbox(self.ctx, self.sandbox):
                return None
            problem = contract.stuck(self.sandbox).message
        except contract.CabinError as error:
            problem = f"The sandbox could not be stopped: {error.message}"
        execute.record_pending_stop(self.project, reason)
        return problem

    def _close(
        self, work: sbx.Session, end: _End, given: Mapping[str, Any] | None
    ) -> None:
        """Stop what has to be stopped, then record the end.

        The record says that the sandbox is being stopped before it is, for what
        runs beside the job.
        """
        if end.stop:
            self.record["stopped"] = True
            data = self.record["data"] if given is None else dict(given)
            # A full disk must not keep the sandbox from being stopped.
            try:
                state.write_record(self.path, {**self.record, "data": data})
            except (contract.CabinError, OSError) as error:
                self.ctx.warn(f"The stop of the job was not recorded: {error}")
            problem = self._stop_sandbox(end.message or "A job was ended.")
            if problem:
                end = _End(
                    end.state, f"{end.message} {problem}", end.exit_code, stop=True
                )
        work.end()
        if isinstance(work, _TaskWork):
            if work.thread.is_alive():
                self.record = {**self.record, "data": dict(given or {})}
            else:
                if work.error:
                    self.record["data"]["error"] = _as_data(
                        _as_error(work.error, self.project), self.ctx.changed
                    )
                if self.ctx.warnings[self.warned :]:
                    self.record["data"]["warnings"] = self.ctx.warnings[self.warned :]
        self._write_end(end)

    def _write_end(self, end: _End) -> None:
        """Write the result, then drop the files that only a live job needs."""
        # The session has ended, so this finishes the output files.
        cut = self.output.close() if self.output else None
        message = end.message
        if cut and message is None:  # for example it ended before it was noticed
            message = (
                f"Only its beginning and end are kept, as {self._passed(cut)}; "
                "redirect the output to a file in the sandbox."
            )
        unwritten = self._unwritten()
        if unwritten and unwritten not in (message or ""):
            message = f"{message} {unwritten}" if message else unwritten
        sizes = [
            path.stat().st_size
            for path in map(self._output, ("stdout", "stderr"))
            if path.exists()
        ]
        self.record["state"] = end.state.value
        self.record["message"] = message
        self.record["exit_code"] = end.exit_code
        self.record["ended_at"] = contract.timestamp()
        shown_cut = any(n > self.limits.output_bytes for n in sizes)
        self.record["truncated"] = bool(cut) or shown_cut
        state.write_record(self.path, self.record)
        for suffix in (".cancel", ".cut", ".lock"):
            jobrecords.side_file(self.path, suffix).unlink(missing_ok=True)

    def _settle(self, wait_s: float) -> None:
        """Carry out a stop that had to wait for this job (design 11)."""
        try:
            execute.settle_pending_stop(self.ctx, self.project, wait_s)
        except Exception as error:  # pylint: disable=broad-exception-caught
            failure = _as_error(error, self.project)
            if failure.code is contract.Exit.CONFLICT:
                return  # other work runs; the stop stays pending
            # The job has ended; its record is where this can still be told.
            note = f"A pending stop was not carried out: {failure.message}"
            old = self.record["message"]
            self.record["message"] = f"{old} {note}" if old else note
            state.write_record(self.path, self.record)

    def _recovery_point(self) -> None:
        """Back up what the job changed, if design 10 asks for it (D-15).

        None is made if the sandbox was stopped for what ``stop`` or the repeated
        check said: it is not started again on its own.
        """
        if self.unchecked or self.record["state"] == contract.JobState.CANCELLED.value:
            return
        seen = len(self.ctx.warnings)
        records = set(self.path.parent.glob("*.json"))
        execute.recovery_point(self.ctx, self.project)
        started = set(self.path.parent.glob("*.json")) - records
        if started and self.kind is contract.JobKind.INSTALL:
            self._stop_again()
        if new := self.ctx.warnings[seen:]:
            # The job has ended; its record is where this can still be told.
            data = self.record["data"]
            data["warnings"] = [*data.get("warnings", []), *new]
            state.write_record(self.path, self.record)

    def _stop_again(self) -> None:
        """Stop the sandbox once the recovery point of an install is made.

        ``install`` leaves the project stopped, and the backup started it again.
        """
        try:
            # This waits for the backup; alone, the sandbox is then stopped.
            with operations.using(
                self.ctx,
                self.project,
                contract.Lock.EXCLUSIVE,
                self.limits.job_timeout_s,
            ):
                pass
        except contract.CabinError as error:
            if error.code is not contract.Exit.CONFLICT:  # busy: it is in use
                self.ctx.warn(error.message)


def main(argv: Sequence[str]) -> int:
    """Run as the worker process."""
    worker = _Worker(json.loads(argv[0]))
    try:
        worker.run()
    except BaseException as error:  # pylint: disable=broad-exception-caught
        # A failure before the report reaches the caller here; one after it is
        # in the job record, or shows as a lost job.
        worker.report(_as_error(error, worker.project))
        return 1
    return 0
