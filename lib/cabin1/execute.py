"""``cabin1 exec``, markers and pending stops (unit C7).

A time limit on the host does not end what runs in the sandbox, so after a
timeout the sandbox is stopped (design 11). The stop waits while other work
holds the project; until then it is a record, or the marker that a killed
``exec`` or ``cp`` left behind.

``project_work``, ``marked``, ``audited``, ``run_inside`` and
``require_success`` are what ``exec`` and ``cp`` share.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import dataclasses
import os
import shlex
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO, cast

from cabin1 import contract, defaults, locks, operations, recovery, sbx, state

# The limit on the host is this much longer than the two limits inside.
_SPARE_S = 5
# What ``timeout`` returns when it ended a command.
_ENDED = (124, 137)
# A job in one of these states had its sandbox stopped.
_STOPPING = (
    contract.JobState.TIMED_OUT.value,
    contract.JobState.CANCELLED.value,
    contract.JobState.LOST.value,
)
_SBX_FAILED = "sbx failed while a command ran."


# --- Pending stops and markers ----------------------------------------------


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
        if not recovery.stop_sandbox(ctx, name):
            raise contract.stuck(name)
        ctx.did_change()
        clear_pending_stops(project)
    return True


@contextlib.contextmanager
def marked(ctx: contract.Context, project: str) -> Iterator[None]:
    """Keep a locked marker while work runs in the project sandbox.

    It is removed when the block ends, also with a ``CabinError``: what that
    error left running is recorded as a pending stop by then. Any other end
    leaves the marker behind.
    """
    path = contract.paths().marker(project, contract.new_id())
    draft = path.with_name(f".{path.name}")
    with locks.file_lock(draft) as got:
        if not got:
            raise RuntimeError(f"a new marker is locked already: {draft.name}")
        os.replace(draft, path)  # it appears locked
        _step(ctx, "marker")
        try:
            yield
        except contract.CabinError:
            path.unlink(missing_ok=True)
            raise
        path.unlink(missing_ok=True)


def _step(ctx: contract.Context, name: str) -> None:
    """Mark a step, if the command that runs has it."""
    if name in ctx.command.steps:
        ctx.step(name)


# --- One command in a sandbox -----------------------------------------------


def output(done: sbx.Completed) -> dict[str, Any]:
    """Return the output of a command for a result."""
    return {
        "stdout": done.stdout.decode("utf-8", "replace"),
        "stderr": done.stderr.decode("utf-8", "replace"),
        "truncated": done.truncated,
    }


def look(project: str) -> str:
    """The command that shows what is in a project."""
    return f"cabin1 exec --project {project} -- ls -la"


def _running(client: sbx.Sbx, name: str) -> bool | None:
    """Tell whether the sandbox still runs; None if sbx does not say."""
    try:
        return any(b.name == name and b.status == "running" for b in client.ls())
    except contract.CabinError:
        return None


def _job_stopped_sandbox(ctx: contract.Context, project: str, since: str) -> bool:
    """Tell whether a job beside the command led to a stop since ``since``.

    Its worker stops the sandbox before it records the end, so a live job past
    its deadline counts too.
    """
    for path in (contract.paths().project(project) / "jobs").glob("*.json"):
        if not contract.valid_id(path.stem):
            continue
        try:
            record = state.read_record(path, ctx.warnings)
        except contract.CabinError as error:
            ctx.warn(error.message)  # the sandbox state is still looked at
            continue
        if record is None:
            continue
        if record.get("state") == contract.JobState.RUNNING.value:
            started = record.get("started_awake")
            limit = record.get("timeout_s")
            if (
                isinstance(started, (int, float))
                and isinstance(limit, int)
                and started + limit <= contract.clock().awake()
                and locks.is_locked(path.with_suffix(".lock"))
            ):
                return True
        elif record.get("state") in _STOPPING:
            ended = record.get("ended_at")
            if isinstance(ended, str) and ended >= since:
                return True
    return False


def _check_not_cut_off(
    ctx: contract.Context,
    client: sbx.Sbx,
    sandbox: str,
    since: str,
    done: sbx.Completed,
) -> None:
    """Raise 11 if a command failed because its sandbox was stopped or lost.

    A local sandbox stays up for a while after its last session, so one that is
    not running right after a command was stopped.
    """
    project = contract.project_of(sandbox)
    if project is None:
        return
    own = sandbox == contract.sandbox_name(project)
    stopped = own and _job_stopped_sandbox(ctx, project, since)
    running = _running(client, sandbox)
    if running is None and own:
        record_pending_stop(project, _SBX_FAILED)
    if running and not stopped:
        return
    raise contract.CabinError(
        contract.Exit.CUT_OFF,
        "The sandbox was stopped or lost while the command ran; check the project "
        "files before repeating it.",
        next=look(project),
        changed=contract.Changed.UNKNOWN,
        data=output(done),
    )


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def run_inside(
    ctx: contract.Context,
    sandbox: str,
    argv: Sequence[str],
    timeout_s: int,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> sbx.Completed:
    """Run one command in a sandbox under ``timeout``; it is never repeated.

    A command that reached its limit is returned with ``timed_out``. A cut off
    command raises 11. In a project sandbox a reached limit and a failure of sbx
    leave a pending stop, which the caller settles after releasing the project.
    """
    limits = state.load_limits()
    client = sbx.Sbx(limits)
    project = contract.project_of(sandbox)
    if project is not None and sandbox != contract.sandbox_name(project):
        project = None  # a helper sandbox is deleted, not stopped
    since = contract.timestamp()
    deadline = contract.Deadline.after(timeout_s)
    ctx.changing()
    try:
        done = client.run(
            sandbox,
            contract.inside(argv, timeout_s, limits.inner_kill_after_s),
            timeout_s=timeout_s + limits.inner_kill_after_s + _SPARE_S,
            stdin=stdin,
            stdout=stdout,
        )
    except contract.CabinError as error:
        if project and error.code is contract.Exit.CUT_OFF:
            if _running(client, sandbox) is not False:
                record_pending_stop(project, _SBX_FAILED)
        raise
    if done.timed_out or (done.exit_code in _ENDED and deadline.expired()):
        if project:
            record_pending_stop(project, "A command reached its time limit.")
        return dataclasses.replace(done, timed_out=True)
    if done.exit_code:
        _check_not_cut_off(ctx, client, sandbox, since, done)
    return done


def run_command(
    ctx: contract.Context,
    project: str,
    argv: Sequence[str],
    timeout_s: int,
    stdin: BinaryIO | None = None,
) -> sbx.Completed:
    """Run a command under ``timeout`` with a marker; a timeout leads to a stop.

    The caller holds the project.
    """
    with marked(ctx, project):
        _step(ctx, "exec")
        name = contract.sandbox_name(project)
        return run_inside(ctx, name, argv, timeout_s, stdin)


def require_success(done: sbx.Completed, on_failure: str, on_timeout: str) -> None:
    """Raise exit code 7 or 6 for a command that did not end well."""
    data = {**output(done), "command_exit_code": done.exit_code}
    if done.timed_out:
        raise contract.CabinError(
            contract.Exit.TIMEOUT,
            "The command reached its time limit and was ended.",
            next=on_timeout,
            data=data,
        )
    if done.exit_code:
        raise contract.CabinError(
            contract.Exit.COMMAND_FAILED,
            f"The command failed with exit code {done.exit_code}.",
            next=on_failure,
            data=data,
        )


# --- What exec and cp do around their work ----------------------------------


def _unknown(project: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.NOT_FOUND,
        f"There is no project {project}.",
        next="cabin1 status --json",
    )


def _require_project(ctx: contract.Context, project: str) -> contract.ProjectRecord:
    record = state.load_project(project, ctx.warnings)
    if record is None:
        raise _unknown(project)
    return record


def _settle_after(ctx: contract.Context, project: str) -> None:
    """Try the stop that is due now; it never replaces the result of the work."""
    try:
        settle_pending_stop(ctx, project, 0)
    except contract.CabinError as error:
        if error.code is not contract.Exit.CONFLICT:  # other work: stays pending
            ctx.warn(f"A pending stop was not carried out: {error.message}")


@contextlib.contextmanager
def project_work(ctx: contract.Context, project: str) -> Iterator[None]:
    """Settle, take the project and a place, and check the sandbox.

    Afterwards the stop that this work may have left is tried. An error gets
    ``cleanup_pending``; a success result has to add it.
    """
    # The record is not read before ``prepare``, which rebuilds a damaged one.
    if project not in state.list_projects():
        raise _unknown(project)
    limits = state.load_limits()
    wait = ctx.args.get("wait")
    end = contract.Deadline.after(limits.lock_wait_s if wait is None else wait)
    client = sbx.Sbx(limits)

    def running() -> list[str]:
        return [box.name for box in client.ls() if box.status != "stopped"]

    used = False
    try:
        ctx.warnings.extend(recovery.prepare(ctx, project, end.remaining()))
        # Without a job, new commands wait for a pending stop (design 11).
        settle_pending_stop(ctx, project, end.remaining())
        with operations.using(ctx, project, contract.Lock.SHARED, end.remaining()):
            used = True
            record = _require_project(ctx, project)
            defaults.require_ready(ctx, project)
            with locks.places(
                [record["sandbox"]], limits.max_running, running, end.remaining()
            ):
                yield
    except contract.CabinError as error:
        if used:
            _settle_after(ctx, project)
        error.data["cleanup_pending"] = pending_stop(project) is not None
        raise
    _settle_after(ctx, project)


@contextlib.contextmanager
def audited(
    ctx: contract.Context, project: str, detail: Mapping[str, Any]
) -> Iterator[None]:
    """Write the audit line of a command, however the block ends."""
    code = contract.Exit.ERROR
    try:
        yield
        code = contract.Exit.OK
    except contract.CabinError as error:
        code = error.code
        raise
    finally:
        state.audit(ctx.command.label, project, code, ctx.changed, detail)


def _exec(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    argv: list[str] = ctx.args["argv"]
    timeout_s: int = ctx.args["timeout"] or state.load_limits().exec_timeout_s
    with project_work(ctx, project):
        with audited(ctx, project, {"timeout_s": timeout_s}):
            done = run_command(ctx, project, argv, timeout_s)
            again = ["cabin1", "run", "--project", project, "--", *argv]
            # A failed "ls -la" must not point to itself.
            on_failure = contract.ASK_OWNER if argv == ["ls", "-la"] else look(project)
            require_success(done, on_failure, shlex.join(again))
    return {
        **output(done),
        "command_exit_code": done.exit_code,
        "cleanup_pending": pending_stop(project) is not None,
    }


COMMANDS = (
    contract.Command(
        name="exec",
        handler=_exec,
        lock=contract.Lock.SHARED,
        steps=("marker", "exec"),
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--timeout", contract.Kind.INT, minimum=1),
        ),
        example=("--project", "t-1", "--", "true"),
        argv=True,
        needs_project=True,
        uses_sandbox=True,
    ),
)
