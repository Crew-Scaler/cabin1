"""The watchdog of an install sandbox (unit D5, design section 8).

A host process of its own, in its own session, so that it goes on when the worker
or the command that started the install is killed. It deletes the install sandbox
when the install ends, when its job is ended or its deadline passes, and sooner
if the global policy or the rules of the sandbox are not what they have to be.

The worker talks to it through its input: ``creating`` before ``sbx create``,
``created`` after it, ``end`` when the install is over. An input that closes
without ``end`` means that the worker is gone. Why the watchdog ended an install
is written beside the job record before the sandbox is deleted.
"""

from __future__ import annotations

import dataclasses
import json
import os
import select
import subprocess  # nosec B404  # starts this release's own watchdog
import sys
from pathlib import Path
from typing import Any

from cabin1 import contract, defaults, jobrecords, operations, recovery, sbx, state

# How often the policy and the rules are looked at (design section 8).
_CHECK_S = 5.0
# A policy that cannot be read is tried twice more within a few seconds.
_TRIES = 3
_TRY_AGAIN_S = 1.0
_SBX_TIMEOUT_S = 3
_POLL_S = 0.2
_START_S = 60.0
_READY = b"ready\n"
_VERDICT = ".watchdog"
_BOOT = (
    "import sys\n"
    "sys.path.insert(0, sys.argv.pop(1))\n"
    "from cabin1 import watchdog\n"
    "sys.exit(watchdog.main(sys.argv[1:]))\n"
)


def _verdict_path(project: str, job_id: str) -> Path:
    return jobrecords.side_file(contract.paths().job(project, job_id), _VERDICT)


def _error(project: str, code: contract.Exit, message: str) -> contract.CabinError:
    temporary = code is contract.Exit.TEMPORARY
    return contract.CabinError(
        code,
        message,
        next=(
            f"cabin1 install --project {project} --json"
            if temporary
            else contract.ASK_OWNER
        ),
        retryable=temporary,
        retry_after_s=60 if temporary else None,
    )


def verdict(project: str, job_id: str) -> contract.CabinError | None:
    """Return why the watchdog ended an install, if it did."""
    found = state.read_record(_verdict_path(project, job_id), [])
    if found is None:
        return None
    return _error(project, contract.Exit(found["code"]), str(found["message"]))


def forget_verdict(project: str, job_id: str) -> None:
    """Delete the verdict of a job once it has been reported."""
    state.delete_record(_verdict_path(project, job_id))


def discard(
    ctx: contract.Context, client: sbx.Sbx, name: str, *, made: bool = True
) -> str | None:
    """Delete an install sandbox; return the problem if it is still there.

    It is never started. One that cannot be deleted is stopped, loses its allow
    rules and gets a deny rule, and its name stays for later commands. Without
    ``made`` the create of the sandbox was not confirmed: the name also stays if
    nothing is listed, as the sandbox may still appear.
    """
    if operations.sandbox_entry(client, name) is not None:
        # One way to remove a leftover, for the watchdog, install and recovery.
        # pylint: disable-next=protected-access
        said = recovery._delete_leftover(ctx, client, name)
        if operations.sandbox_entry(client, name) is not None:
            return said
    elif not made:
        operations.keep_name(ctx, name)  # again, if a command has dropped it
        return None
    state.delete_record(operations.kept_file(name))
    return None


class Guard:
    """The watchdog of one install, as its worker sees it."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process

    def _say(self, word: str) -> None:
        stdin = self.process.stdin
        if stdin is None or stdin.closed:
            return
        try:
            stdin.write(f"{word}\n".encode())
            stdin.flush()
        except BrokenPipeError:
            stdin.close()  # it is gone, which ``alive`` tells

    def creating(self) -> None:
        """Say that the sandbox is about to be created."""
        self._say("creating")

    def created(self) -> None:
        """Say that the sandbox exists."""
        self._say("created")

    def alive(self) -> bool:
        """Tell whether the watchdog still runs."""
        return self.process.poll() is None

    def end(self) -> None:
        """Say that the install is over."""
        self._say("end")
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()

    def wait(self, timeout_s: float) -> int | None:
        """Return the exit code of the watchdog, or None if it still runs."""
        try:
            return self.process.wait(timeout_s)
        except subprocess.TimeoutExpired:
            return None


def start(
    project: str, sandbox: str, job_id: str, deadline: contract.Deadline
) -> Guard:
    """Start the watchdog of an install sandbox; it has looked once on return."""
    if not sbx.is_install_name(sandbox) or contract.project_of(sandbox) != project:
        raise ValueError(f"not an install sandbox of project {project}: {sandbox!r}")
    request = {
        "project": project,
        "sandbox": sandbox,
        "job": job_id,
        "until": deadline.at,  # the time awake is the same for every process
    }
    lib = str(Path(__file__).resolve().parents[1])
    # pylint: disable-next=consider-using-with  # goes on without the worker
    process = subprocess.Popen(  # nosec B603  # this release's own watchdog
        [sys.executable, "-P", "-c", _BOOT, lib, json.dumps(request)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd="/",
        start_new_session=True,
    )
    guard = Guard(process)
    assert process.stdout is not None  # nosec B101  # a pipe was asked for
    with process.stdout as answer:
        ready, _, _ = select.select([answer], [], [], _START_S)
        if ready and answer.readline() == _READY:
            return guard
    if process.stdin:
        process.stdin.close()  # which ends one that is only slow
    raise _error(
        project,
        contract.Exit.TEMPORARY,
        "The watchdog of the install sandbox did not start.",
    )


# --- The watchdog process -----------------------------------------------------


# pylint: disable-next=too-many-instance-attributes  # the state of one watch
class _Watch:
    """One install sandbox, watched until it is gone."""

    def __init__(self, request: dict[str, Any]) -> None:
        self.project: str = request["project"]
        self.name: str = request["sandbox"]
        self.job: str = request["job"]
        self.deadline = contract.Deadline(float(request["until"]))
        self.ctx = contract.Context(contract.discover().get("install"), {})
        self.limits = state.load_limits()
        self.client = sbx.Sbx(self.limits)
        # A look must not take long: it is repeated instead.
        self.quick = sbx.Sbx(
            dataclasses.replace(
                self.limits,
                sbx_attempts=1,
                sbx_timeout_s=min(self.limits.sbx_timeout_s, _SBX_TIMEOUT_S),
                sbx_kill_after_s=1,
            )
        )
        self.said = b""
        self.creating = self.created = self.seen = False
        self.over = False  # the sandbox has to go
        self.next_check = self.next_exposure = contract.Deadline.after(0)

    def _words(self) -> tuple[list[str], bool]:
        """Return what the worker said; True if its end of the pipe is closed."""
        ready, _, _ = select.select([0], [], [], _POLL_S)
        if not ready:
            return [], False
        part = os.read(0, 4096)
        *lines, self.said = (self.said + part).split(b"\n")
        return [line.decode("ascii", "replace") for line in lines], not part

    def _job_over(self) -> bool:
        """Tell whether the job was asked to end or has ended."""
        path = contract.paths().job(self.project, self.job)
        if any(
            jobrecords.side_file(path, suffix).exists()
            for suffix in (".cancel", ".lost")
        ):
            return True
        try:
            record = state.read_record(path, self.ctx.warnings)
        except contract.CabinError:
            return True  # nobody can say that the job goes on
        return record is not None and bool(
            record.get("stopped") or record.get("state") != "running"
        )

    def _problem(self) -> tuple[contract.Exit, str] | None:
        """Look at the policy and the rules once."""
        rules = self.quick.policy_rules(None)
        if not any(sbx.is_default_deny(rule) for rule in rules):
            return contract.Exit.REFUSED, "The global network policy is not deny-all."
        # The same meaning of "global allow rule" as in the checks of section 6.
        # pylint: disable-next=protected-access
        if any(defaults._global_allow(rule) for rule in rules):
            return contract.Exit.REFUSED, "The global policy has an allow rule."
        if not self.created:
            return None
        # pylint: disable-next=protected-access  # with the quick client
        found = defaults._rule_findings(self.quick, self.name, True)
        if self.next_exposure.expired():
            found += defaults.exposed(self.ctx, self.name, install=True)
            self.next_exposure = contract.Deadline.after(self.limits.check_interval_s)
        for finding in found:
            if finding.effect is contract.Effect.BLOCKED:
                return contract.Exit.REFUSED, finding.message
        return None

    def check(self) -> None:
        """Look, again if need be; write the verdict if the sandbox has to go."""
        problem: tuple[contract.Exit, str] | None = None
        for attempt in range(1, _TRIES + 1):
            try:
                problem = self._problem()
                break
            except contract.CabinError as error:
                problem = (
                    contract.Exit.TEMPORARY,
                    f"The network policy could not be read. {error.message}",
                )
                if attempt < _TRIES:
                    contract.clock().sleep(_TRY_AGAIN_S)
        if problem and problem[0] is contract.Exit.TEMPORARY and self._deleted():
            problem = None  # sbx does not answer for a sandbox that install deleted
        self.next_check = contract.Deadline.after(_CHECK_S)
        if problem is None:
            return
        self.over = True
        code, message = problem
        record = {"format": contract.FORMAT, "code": int(code), "message": message}
        # If this cannot be written, ``run`` still deletes the sandbox.
        state.write_record(_verdict_path(self.project, self.job), record)

    def _deleted(self) -> bool:
        """Tell whether the sandbox was there and is listed no more."""
        if not self.created:
            return False
        try:
            return operations.sandbox_entry(self.quick, self.name) is None
        except contract.CabinError:
            return False

    def _remove(self) -> bool:
        """Try to delete the sandbox; True if it is not there."""
        try:
            if operations.sandbox_entry(self.client, self.name) is not None:
                self.seen = True
            made = self.seen or self.created or not self.creating
            return discard(self.ctx, self.client, self.name, made=made) is None
        except contract.CabinError:
            return False  # tried again; the kept name is there for later commands

    def watch(self) -> None:
        """Watch until the worker ends or is gone."""
        retry = contract.Deadline.after(0)
        while True:
            words, closed = self._words()
            self.creating = self.creating or "creating" in words
            if "created" in words:
                self.created = True
                self.next_check = retry = contract.Deadline.after(0)
            if "end" in words or closed:
                return
            if not self.over and (self.deadline.expired() or self._job_over()):
                self.over = True
            if not self.over and self.next_check.expired():
                self.check()
            if self.over and retry.expired():
                self._remove()
                retry = contract.Deadline.after(_CHECK_S)

    def clear(self, orphan: bool) -> None:
        """Delete the sandbox, with growing waits; give up after a while.

        After an ``orphan`` create, the sandbox may still appear; its name is
        kept until it was seen.
        """
        give_up = contract.Deadline.after(self.limits.stop_timeout_s)
        appears_by = contract.Deadline.after(self.limits.create_timeout_s)
        pause = _POLL_S
        while True:
            if self._remove():
                if not orphan or self.seen or appears_by.expired():
                    return
            elif give_up.expired():
                return  # later commands try again
            contract.clock().sleep(pause)
            pause = min(pause * 2, _CHECK_S)

    def run(self) -> None:
        """Watch, then delete; delete also if the watching fails."""
        try:
            self.check()
            sys.stdout.buffer.write(_READY)
            sys.stdout.buffer.flush()
            self.watch()
        finally:
            # A create that was not confirmed may still make the sandbox, also
            # after the install has ended.
            self.clear(self.creating and not self.created)


def main(argv: list[str]) -> int:
    """Run as the watchdog process."""
    _Watch(json.loads(argv[0])).run()
    return 0
