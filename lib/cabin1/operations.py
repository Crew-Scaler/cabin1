"""Operation records and interrupted work (unit C2, design section 11).

A command registers its own recovery by giving ``recover`` in its ``Command``;
``settle`` looks it up by the command name in the record. That name includes the
variant flag, so that ``rm --without-backup`` is not taken for ``rm``.

``recover`` gets a context of the recorded command, in which ``args`` holds only
``project``, and runs while the record is locked. For a command that takes the
project alone or runs its job, it also has the project alone and the sandbox
stopped. A recovery that raises keeps the record.

The record of an owner-only command is never recovered. It is marked as left to
the owner and deleted when a repeat of the command succeeds.

``stop_sandbox`` of unit C9 is here, below every module that stops a sandbox,
because a settle needs it and it reads the records.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol, cast

from cabin1 import contract, locks, sbx, state

# Commands that need neither the project alone nor a stop to be recovered.
_BESIDE = (contract.Lock.SHARED, contract.Lock.NONE)
# Set in ``data`` of a record that waits for the owner.
_LEFT = "left_to_owner"
# A look at a lock holds it for a moment; wait that out.
_RECORD_WAIT_S = 1.0
_POLL_S = 0.02

_Commands = Mapping[str, contract.Command]


class Operation(Protocol):
    """A live operation record, locked while the work goes on."""

    id: str

    def step(self, name: str) -> None:
        """Record the step on disk, then call ``ctx.step``."""

    def note(self, **data: Any) -> None:
        """Add to ``data`` of the record, before the noted thing is created."""


class _Live:
    """The record of the work that this process does."""

    def __init__(
        self, ctx: contract.Context, path: Path, record: contract.OperationRecord
    ) -> None:
        self.id = record["id"]
        self._ctx = ctx
        self._path = path
        self._record = record

    def save(self) -> None:
        """Write the record."""
        state.write_record(self._path, self._record)

    def step(self, name: str) -> None:
        """Record the step on disk, then call ``ctx.step``."""
        self._record["step"] = name
        self.save()
        self._ctx.step(name)

    def note(self, **data: Any) -> None:
        """Add to ``data`` of the record, before the noted thing is created."""
        self._record["data"].update(data)
        self.save()


def _lock_file(project: str, item: str) -> Path:
    """The lock of a record. The record itself is replaced at every write."""
    return contract.paths().operation(project, item).with_suffix(".lock")


def _forget(project: str, item: str) -> None:
    state.delete_record(contract.paths().operation(project, item))
    _lock_file(project, item).unlink(missing_ok=True)


def _ids(project: str) -> list[str]:
    folder = contract.paths().project(project) / "operations"
    return sorted(p.stem for p in folder.glob("*.json") if contract.valid_id(p.stem))


def _projects() -> list[str]:
    folder = contract.paths().projects
    if not folder.is_dir():
        return []
    return sorted(
        p.name
        for p in folder.iterdir()
        if p.is_dir() and contract.valid_project(p.name)
    )


def _read(
    project: str, item: str, warnings: list[str]
) -> contract.OperationRecord | None:
    found = state.read_record(contract.paths().operation(project, item), warnings)
    if found is None:
        return None
    if not isinstance(found.get("command"), str) or not isinstance(
        found.get("data"), dict
    ):
        raise contract.CabinError(
            contract.Exit.ERROR,
            f"Operation record {item} of project {project} is not valid.",
            next=contract.ASK_OWNER,
        )
    # Where the file is says whose record it is, not what it says itself.
    return cast(contract.OperationRecord, {**found, "id": item, "project": project})


@contextlib.contextmanager
def operation(
    ctx: contract.Context, project: str, sandbox: str, sandbox_id: str | None
) -> Iterator[Operation]:
    """Write and lock a record for the command of ``ctx``.

    The record is deleted when the block ends normally. It stays, as
    interrupted work, if the block raises or the process dies.
    """
    item = contract.new_id()
    path = contract.paths().operation(project, item)
    lock = _lock_file(project, item)
    record: contract.OperationRecord = {
        "format": contract.FORMAT,
        "id": item,
        "command": ctx.command.label,
        "project": project,
        "sandbox": sandbox,
        "sandbox_id": sandbox_id,
        "step": "",
        "started_at": contract.timestamp(),
        "data": {},
    }
    with locks.file_lock(lock, _RECORD_WAIT_S) as got:
        if not got:
            raise RuntimeError(f"a new record is locked already: {item}")
        live = _Live(ctx, path, record)
        live.save()
        yield live
        if ctx.command.owner_only:
            # This is the owner's repeat: earlier interrupted runs are done with.
            for old in unfinished(project, ctx.warnings):
                if old["command"] == ctx.command.label and old["id"] != item:
                    if not is_live(old):
                        _forget(project, old["id"])
        _forget(project, item)


def unfinished(
    project: str | None, warnings: list[str]
) -> list[contract.OperationRecord]:
    """Return all unfinished records, live or interrupted. Changes nothing."""
    found: list[contract.OperationRecord] = []
    for name in _projects() if project is None else [project]:
        for item in _ids(name):
            try:
                record = _read(name, item, warnings)
            except contract.CabinError as error:
                warnings.append(error.message)  # a report goes on
                continue
            if record is not None:
                found.append(record)
    return found


def is_live(record: contract.OperationRecord) -> bool:
    """Tell whether a process still holds the lock of the record."""
    return locks.is_locked(_lock_file(record["project"], record["id"]))


# --- Stopping a sandbox -------------------------------------------------------


def _limits(ctx: contract.Context) -> contract.Limits:
    """Return the limits; the shipped ones if the configuration cannot be used.

    Stopping a sandbox has to work with a damaged ``config.json`` as well.
    """
    try:
        return state.load_limits()
    except contract.CabinError as error:
        ctx.warn(f"The shipped limits are used. {error.message}")
        text = (contract.share_dir() / "limits.json").read_text("utf-8")
        return contract.Limits.from_json(json.loads(text))


def sandbox_entry(client: sbx.Sbx, name: str) -> sbx.SandboxInfo | None:
    """Return the sandbox of that name as sbx lists it, or None."""
    return next((entry for entry in client.ls() if entry.name == name), None)


def _differs(ctx: contract.Context, name: str, entry: sbx.SandboxInfo) -> bool:
    """Tell whether a project sandbox is another one than cabin1 recorded."""
    project = contract.project_of(name)
    if project is None or name != contract.sandbox_name(project):
        return False
    try:
        record = state.load_project(project, ctx.warnings)
    except contract.CabinError:
        return False  # it says nothing; ``_mark_stuck`` reports a damaged one
    if record is None or record["sandbox_id"] is None:
        return False
    return entry.id != record["sandbox_id"]


def replaced_sandbox(ctx: contract.Context, name: str) -> bool:
    """Tell whether the sandbox of that name is not the recorded one."""
    entry = sandbox_entry(sbx.Sbx(_limits(ctx)), name)
    return entry is not None and _differs(ctx, name, entry)


def _mark_stuck(ctx: contract.Context, name: str, stuck: bool) -> None:
    """Note in the project record whether its sandbox cannot be stopped."""
    project = contract.project_of(name)
    if project is None or name != contract.sandbox_name(project):
        return  # a helper sandbox has no record
    try:
        record = state.load_project(project, ctx.warnings)
    except state.Damaged as error:
        ctx.warn(error.message)
        return
    if record is None or (record["stuck"] is not None) == stuck:
        return
    record["stuck"] = contract.timestamp() if stuck else None
    ctx.changing()
    state.save_project(record)
    ctx.did_change()


def kept_file(name: str) -> Path:
    """Return the file that keeps the name of an install sandbox until it is gone.

    An operation record ends before that if the sandbox could not be removed, so
    the name is kept here as well.
    """
    return contract.paths().install_name(contract.project_of(name) or "", name)


def keep_name(ctx: contract.Context, name: str) -> None:
    """Keep the name of an install sandbox until that sandbox is gone.

    A failure, as with a full disk, must keep no sandbox from being stopped or
    removed, so it is only said.
    """
    path = kept_file(name)
    if path.is_file():
        return
    try:
        state.write_record(path, {"format": contract.FORMAT})
    except (contract.CabinError, OSError) as error:
        ctx.warn(f"The name of install sandbox {name} was not kept: {error}")


def _keep_names(ctx: contract.Context, name: str) -> None:
    """Keep the install sandbox names that the records of a project hold.

    A settled record is deleted, also if its sandbox could not be removed.
    """
    project = contract.project_of(name)
    if project is None:
        return
    for record in unfinished(project, ctx.warnings):
        text = json.dumps([record["sandbox"], record["data"]])
        for found in re.findall(r'"(cabin1-[a-z0-9.-]+)"', text):
            if sbx.is_install_name(found):
                keep_name(ctx, found)


def stop_sandbox(ctx: contract.Context, name: str) -> bool:
    """Stop a sandbox and record a stuck one. False if it is stuck.

    True also for a sandbox that does not exist, and for a project sandbox that
    is not the recorded one: it is left as it is (design 9). A settle stops the
    sandbox of a project before it recovers, so the recorded helper names are kept
    here.
    """
    _keep_names(ctx, name)
    client = sbx.Sbx(_limits(ctx))
    entry = sandbox_entry(client, name)
    if entry is not None and _differs(ctx, name, entry):
        ctx.warn(f"Sandbox {name} is not the one cabin1 created; it is not stopped.")
        return True
    if entry is not None:
        running = entry.status != "stopped"
        if running:
            ctx.changing()
        if not client.stop(name):
            _mark_stuck(ctx, name, True)
            return False
        if running:
            ctx.did_change()
    _mark_stuck(ctx, name, False)
    return True


def _interrupted(project: str, warnings: list[str]) -> list[contract.OperationRecord]:
    """Return the records to settle. An unreadable one stops the caller."""
    found = []
    for item in _ids(project):
        record = _read(project, item, warnings)
        if record is None or record["data"].get(_LEFT) or is_live(record):
            continue
        # Work deletes its record before it releases the lock: a record that is
        # still there now was not just finished.
        if _read(project, item, warnings) is not None:
            found.append(record)
    return found


def _command_of(
    commands: _Commands, record: contract.OperationRecord
) -> contract.Command:
    command = commands.get(record["command"])
    if command is None or (command.recover is None and not command.owner_only):
        raise contract.CabinError(
            contract.Exit.ERROR,
            f"`cabin1 {record['command']}` was interrupted in project "
            f"{record['project']} and nothing can recover it.",
            next=contract.ASK_OWNER,
        )
    return command


def _stop(ctx: contract.Context, project: str) -> None:
    """Stop the project's sandbox; its name is not taken from a record."""
    name = contract.sandbox_name(project)
    if not stop_sandbox(ctx, name):
        raise contract.stuck(name)


def _recover(
    ctx: contract.Context,
    command: contract.Command,
    record: contract.OperationRecord,
) -> list[str]:
    if command.owner_only or command.recover is None:
        record["data"][_LEFT] = True
        path = contract.paths().operation(record["project"], record["id"])
        state.write_record(path, record)
        return [
            f"The interrupted `cabin1 {command.label}` of project "
            f"{record['project']} is left to the owner, who runs it again."
        ]
    # Its recovery steps are declared by the recorded command, not by this one.
    own = contract.Context(command, {"project": record["project"]}, ctx.warnings)
    try:
        done = command.recover(own, record)
    finally:
        if own.changed is not contract.Changed.NO:
            ctx.changing()
        if own.changed is contract.Changed.YES:
            ctx.did_change()
    _forget(record["project"], record["id"])
    return done


def _settle_one(
    ctx: contract.Context, commands: _Commands, project: str, item: str
) -> list[str]:
    lock = _lock_file(project, item)
    with locks.file_lock(lock, _RECORD_WAIT_S) as got:
        if not got:
            return []  # another process works on it
        record = _read(project, item, ctx.warnings)
        if record is None:
            lock.unlink(missing_ok=True)
            return []
        if record["data"].get(_LEFT):
            return []
        command = _command_of(commands, record)
        ctx.changing()
        if command.lock not in _BESIDE:
            _stop(ctx, project)
        done = _recover(ctx, command, record)
        ctx.did_change()
        return done


def _need_alone(
    ctx: contract.Context, commands: _Commands, project: str
) -> list[contract.OperationRecord]:
    return [
        record
        for record in _interrupted(project, ctx.warnings)
        if _command_of(commands, record).lock not in _BESIDE
    ]


@contextlib.contextmanager
def using(
    ctx: contract.Context,
    project: str,
    mode: contract.Lock,
    wait_s: float,
    holder: contract.Active | None = None,
) -> Iterator[None]:
    """Use a project: settle interrupted work, lock, and look again.

    The entry point for every command that uses the sandbox (steps 1 to 4 of
    "Interrupted operations"). What was settled is added to the warnings. Alone,
    the sandbox is stopped first. ``holder`` is what others see as ``active``; a
    worker gives its job ID and deadline.
    """
    if holder is None:
        holder = {
            "id": contract.new_id(),
            "command": ctx.command.label,
            "deadline": None,
        }
    end = contract.Deadline.after(wait_s)
    while True:
        for message in settle(ctx, project, end.remaining()):
            ctx.warn(message)
        with locks.project_lock(project, mode, end.remaining(), holder):
            if not _interrupted(project, ctx.warnings):
                if mode is contract.Lock.EXCLUSIVE:
                    _stop(ctx, project)
                yield
                return
        contract.clock().sleep(_POLL_S)


def settle(ctx: contract.Context, project: str, wait_s: float) -> list[str]:
    """Recover the interrupted work of a project and say what was done.

    Call it without holding the project.
    """
    end = contract.Deadline.after(wait_s)
    if not _interrupted(project, ctx.warnings):
        return []
    commands = {c.label: c for c in contract.discover().commands.values()}
    done: list[str] = []
    for record in _interrupted(project, ctx.warnings):
        if _command_of(commands, record).lock in _BESIDE:
            done += _settle_one(ctx, commands, project, record["id"])
    holder: contract.Active = {
        "id": contract.new_id(),
        "command": ctx.command.label,
        "deadline": None,
    }
    # Looked at again in every turn: another process may have done the work.
    while _need_alone(ctx, commands, project):
        taken = False
        try:
            with locks.project_lock(project, contract.Lock.EXCLUSIVE, 0, holder):
                taken = True
                for record in _need_alone(ctx, commands, project):
                    done += _settle_one(ctx, commands, project, record["id"])
        except contract.CabinError as error:
            if taken or error.code is not contract.Exit.CONFLICT:
                raise
            if end.expired() and _need_alone(ctx, commands, project):
                raise
            contract.clock().sleep(_POLL_S)
    return done
