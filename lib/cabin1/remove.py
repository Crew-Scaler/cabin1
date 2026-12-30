"""``cabin1 rm`` and ``rm --without-backup`` (unit D4, design 9, 10 and 11).

``rm`` removes a sandbox only with a checked backup of its current files and
only if its ID is the recorded one. An interrupted ``rm`` is finished by the
next command under the same two conditions. ``rm --without-backup`` is for the
owner and is never finished by recovery.

The backups of a removed project stay, so that the owner can restore it.
``restore`` and ``setup --update-sbx`` use the functions below the first line.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, cast

from cabin1 import (
    backup,
    contract,
    defaults,
    execute,
    locks,
    manifest,
    operations,
    pending,
    presence,
    recovery,
    sbx,
    state,
)

_STEPS = ("check", "backup", "remove", "forget")
_UNSAFE_STEPS = ("check", "remove", "forget")
_RM = "rm"
_UNSAFE = "rm --without-backup"
_TIME = "%Y-%m-%dT%H:%M:%SZ"
# How many names a warning lists.
_NAMES = 5


# --- Shared with restore and update -----------------------------------------


def wait_s(ctx: contract.Context, limits: contract.Limits) -> float:
    """Return how long the command waits for a busy project."""
    wait = ctx.args.get("wait")
    return limits.lock_wait_s if wait is None else wait


def running(client: sbx.Sbx) -> Callable[[], list[str]]:
    """Return what ``locks.places`` asks for the sandboxes that take a place."""
    return lambda: [box.name for box in client.ls() if box.status != "stopped"]


def unknown(project: str) -> contract.CabinError:
    """Return the error for a project that cabin1 does not know."""
    return contract.CabinError(
        contract.Exit.NOT_FOUND,
        f"There is no project {project}.",
        next="cabin1 status --json",
    )


def another(name: str) -> contract.CabinError:
    """Return the error for a sandbox that is not the recorded one."""
    return contract.CabinError(
        contract.Exit.CONFLICT,
        f"Sandbox {name} is not the one cabin1 recorded; it is left alone.",
        next=contract.ASK_OWNER,
    )


def noted_backup(
    ctx: contract.Context, project: str, item: object
) -> contract.BackupRecord | None:
    """Return the backup of this ID, if it has its record and its file.

    No checksum is compared. ``item`` may come from a record or the caller.
    """
    if not isinstance(item, str) or not contract.valid_id(item):
        return None
    paths = contract.paths()
    found = state.read_record(paths.backup_record(project, item), ctx.warnings)
    if found is None or found.get("id") != item:
        return None
    if not paths.backup(project, item).is_file():
        return None
    return cast(contract.BackupRecord, found)


def verified_backup(
    ctx: contract.Context, project: str, origin: str
) -> contract.BackupRecord:
    """Return a checked backup of the current files of a project.

    The caller holds the project alone and has had its sandbox checked. The
    newest backup is used if it passes its checksum and nothing changed since;
    otherwise a new one is made.
    """
    latest = backup.latest(project, ctx.warnings)
    if latest is not None:
        try:
            backup.check(project, latest)
        except contract.CabinError as error:
            ctx.warn(f"{error.message} A new backup is made.")
        else:
            if backup.unchanged(ctx, project, latest):
                return latest
    made = backup.create(ctx, project, origin)
    backup.check(project, made)
    return made


def remove_sandbox(ctx: contract.Context, name: str, sandbox_id: str | None) -> bool:
    """Remove the sandbox if it still has this ID; False if there is none."""
    client = sbx.Sbx(state.load_limits())
    entry = operations.sandbox_entry(client, name)
    if entry is None:
        return False
    if entry.id != sandbox_id:
        raise another(name)
    ctx.changing()
    client.remove(name)
    ctx.did_change()
    return True


# --- rm ----------------------------------------------------------------------


def _forget(ctx: contract.Context, project: str) -> None:
    """Forget a project whose sandbox is gone; its backups stay."""
    ctx.changing()
    pending.clear_pending_stops(project)
    state.delete_record(contract.paths().seed_manifest(project))
    state.delete_project(project)  # last, so that a repeat finds the project
    ctx.did_change()


def _interrupted(
    ctx: contract.Context, project: str, *commands: str
) -> list[contract.OperationRecord]:
    """Return the unfinished records of these commands that nobody works on."""
    return [
        record
        for record in operations.unfinished(project, ctx.warnings)
        if record["command"] in commands and not operations.is_live(record)
    ]


def _warn_tracked(
    ctx: contract.Context, project: str, saved: contract.BackupRecord
) -> None:
    """Warn if folders that the backup skipped hold tracked files (design 10)."""
    seeded = manifest.load(project, ctx.warnings)
    if seeded is None:
        return
    held = [
        folder
        for folder in (str(item).strip("/") for item in saved["skipped"])
        if any(item.path.startswith(f"{folder}/") for item in seeded.items)
    ]
    if not held:
        return
    names = ", ".join(held[:_NAMES]) + (", ..." if len(held) > _NAMES else "")
    ctx.warn(
        f"The backup skipped folders that hold tracked files ({names}); only the "
        "tracked files in them are kept."
    )


def _result(project: str, removed: bool, item: str | None) -> dict[str, Any]:
    return {
        "project": project,
        "sandbox": contract.sandbox_name(project),
        "removed": removed,
        "backup": item,
    }


def _back_up_and_remove(
    ctx: contract.Context, record: contract.ProjectRecord
) -> dict[str, Any]:
    """Remove the sandbox of a project after a checked backup."""
    project, name = record["project"], record["sandbox"]
    failure: contract.CabinError | None = None
    with operations.operation(ctx, project, name, record["sandbox_id"]) as operation:
        try:
            operation.step("check")
            recovery.start_checked(ctx, project, False)
            operation.step("backup")
            saved = verified_backup(ctx, project, "agent")
        except contract.CabinError as error:
            failure = error  # nothing was removed, so nothing is to be recovered
        else:
            operation.note(backup=saved["id"])
            _warn_tracked(ctx, project, saved)
            operation.step("remove")
            removed = remove_sandbox(ctx, name, record["sandbox_id"])
            operation.step("forget")
            _forget(ctx, project)
    if failure:
        raise failure
    return _result(project, removed, saved["id"])


def _remove(ctx: contract.Context) -> dict[str, Any]:
    """Run ``rm``."""
    project: str = ctx.args["project"]
    name = contract.sandbox_name(project)
    if project not in state.list_projects() and not operations.unfinished(
        project, ctx.warnings
    ):
        raise unknown(project)
    limits = state.load_limits()
    end = contract.Deadline.after(wait_s(ctx, limits))
    earlier = [r["data"].get("backup") for r in _interrupted(ctx, project, _RM)]
    for message in recovery.prepare(ctx, project, end.remaining()):
        ctx.warn(message)
    client = sbx.Sbx(limits)
    with operations.using(ctx, project, ctx.command.lock, end.remaining()):
        record = state.load_project(project, ctx.warnings)
        if record is None:
            ctx.step("check")
            finished = [item for item in earlier if item]
            if not finished:
                raise unknown(project)
            return _result(project, True, finished[-1])  # the settle removed it
        entry = operations.sandbox_entry(client, name)
        if record["sandbox_id"] is None and entry is None:
            # An interrupted ``create``: there is nothing to back up or remove.
            ctx.step("check")
            ctx.warn(f"Project {project} never had a sandbox.")
            with execute.audited(ctx, project, {}):
                _forget(ctx, project)
            return _result(project, False, None)
        if entry is not None and record["sandbox_id"] not in (None, entry.id):
            raise another(name)
        # A blocked sandbox is not started for a backup (design 10).
        defaults.require_ready(ctx, project)
        with locks.places([name], limits.max_running, running(client), end.remaining()):
            detail: dict[str, Any] = {}
            with execute.audited(ctx, project, detail):
                result = _back_up_and_remove(ctx, record)
                detail["backup"] = result["backup"]
    return result


def _finishable(
    ctx: contract.Context,
    operation: contract.OperationRecord,
    record: contract.ProjectRecord,
) -> contract.BackupRecord | str:
    """Return the backup that lets an interrupted ``rm`` go on, or why not."""
    project = operation["project"]
    try:
        saved = noted_backup(ctx, project, operation["data"].get("backup"))
        if saved is None:
            return "No complete backup is noted for it."
        backup.check(project, saved)
    except contract.CabinError as error:
        return error.message
    name = contract.sandbox_name(project)
    sandbox_id = operation["sandbox_id"]
    entry = operations.sandbox_entry(sbx.Sbx(state.load_limits()), name)
    if sandbox_id is None or sandbox_id != record["sandbox_id"]:
        return "It was for another sandbox than the recorded one."
    if entry is not None and entry.id != sandbox_id:
        return another(name).message
    if entry is None and operation["step"] not in ("remove", "forget"):
        return f"Sandbox {name} is gone, but not through it."
    return saved


def _recover(ctx: contract.Context, operation: contract.OperationRecord) -> list[str]:
    """Finish an interrupted ``rm``, or say why nothing is removed (design 11)."""
    ctx.step("recover")
    project = operation["project"]
    record = state.load_project(project, ctx.warnings)
    if record is None:
        return []  # it had got as far as forgetting the project
    saved = _finishable(ctx, operation, record)
    if isinstance(saved, str):
        return [f"The interrupted rm of project {project} removed nothing. {saved}"]
    with execute.audited(ctx, project, {"backup": saved["id"]}):
        remove_sandbox(ctx, contract.sandbox_name(project), operation["sandbox_id"])
        ctx.step("finish")
        _forget(ctx, project)
    return [
        f"The interrupted rm of project {project} was finished; backup "
        f"{saved['id']} holds its files."
    ]


# --- rm --without-backup ------------------------------------------------------


def _age_s(created_at: str) -> int | None:
    try:
        made = datetime.strptime(created_at, _TIME).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0, int(contract.clock().now() - made.timestamp()))


def _age_words(age: int | None) -> str:
    if age is None:
        return "of unknown age"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if age >= size:
            count = age // size
            return f"{count} {unit}{'' if count == 1 else 's'} old"
    return "less than a minute old"


def _details(entry: sbx.SandboxInfo) -> dict[str, Any]:
    """Return what the owner is shown of a sandbox without a recorded ID."""
    return {
        "name": entry.name,
        "id": entry.id,
        "status": entry.status,
        "created_at": entry.created_at,
        "cpus": entry.raw.get("cpus"),
        "memory": entry.raw.get("memory"),
    }


def _settle(ctx: contract.Context, project: str, seconds: float) -> None:
    """Settle interrupted work; a broken sandbox does not keep it from removal."""
    try:
        for message in recovery.prepare(ctx, project, seconds):
            ctx.warn(message)
    except contract.CabinError as error:
        if error.code is not contract.Exit.REFUSED:  # stuck or exposed
            raise
        ctx.warn(error.message)


def _not_recorded(name: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.CONFLICT,
        f"Sandbox {name} exists and is not one that cabin1 recorded; the owner "
        "removes it with sbx.",
        next=contract.ASK_OWNER,
    )


def _drop(
    ctx: contract.Context, record: contract.ProjectRecord, confirmed: str | None
) -> bool:
    """Remove and forget, for the owner; tell whether a sandbox was removed."""
    project, name = record["project"], record["sandbox"]
    with operations.operation(ctx, project, name, record["sandbox_id"]) as operation:
        operation.step("check")
        operation.step("remove")
        removed = remove_sandbox(ctx, name, confirmed)
        operation.step("forget")
        _forget(ctx, project)
    return removed


def _question(
    project: str,
    newest: contract.BackupRecord | None,
    details: dict[str, Any] | None,
) -> str:
    """Return what the owner is asked to confirm, with the age of the backup."""
    shown = "there is no backup of it"
    if newest is not None:
        age = _age_words(_age_s(newest["created_at"]))
        shown = f"the newest backup {newest['id']} is {age}"
    if details:
        shown += (
            f"; cabin1 never recorded the ID of sandbox {details['name']}, which "
            f"has ID {details['id']}, is {details['status']} and was created "
            f"{details['created_at']}"
        )
    return f"remove project {project} without a backup; {shown}"


def _already_removed(
    ctx: contract.Context, client: sbx.Sbx, project: str, name: str
) -> None:
    """End the work of an interrupted removal that had forgotten the project."""
    if operations.sandbox_entry(client, name) is not None:
        raise _not_recorded(name)
    # A record of the owner's command clears the interrupted ones before it.
    with operations.operation(ctx, project, name, None) as operation:
        operation.step("check")


def _remove_confirmed(
    ctx: contract.Context,
    client: sbx.Sbx,
    project: str,
    details: dict[str, Any] | None,
    end: contract.Deadline,
) -> bool:
    """Remove what the owner confirmed; tell whether a sandbox was removed."""
    name = contract.sandbox_name(project)
    holder: contract.Active = {
        "id": contract.new_id(),
        "command": ctx.command.label,
        "deadline": None,
    }
    # Not ``operations.using``: it stops the sandbox, which a broken one may not.
    with locks.project_lock(project, ctx.command.lock, end.remaining(), holder):
        record = state.load_project(project, ctx.warnings)
        if record is None:
            _already_removed(ctx, client, project, name)
            return True
        confirmed = record["sandbox_id"]
        if confirmed is None and details:
            confirmed = details["id"]
        # Refused before any record of the operation is written.
        entry = operations.sandbox_entry(client, name)
        if entry is not None and entry.id != confirmed:
            raise another(name)
        with execute.audited(ctx, project, {}):
            return _drop(ctx, record, confirmed)


def _remove_unsafe(ctx: contract.Context) -> dict[str, Any]:
    """Run ``rm --without-backup``."""
    project: str = ctx.args["project"]
    name = contract.sandbox_name(project)
    limits = state.load_limits()
    end = contract.Deadline.after(wait_s(ctx, limits))
    client = sbx.Sbx(limits)
    # What the owner is shown; an sbx that is missing or hangs ends here.
    entry = operations.sandbox_entry(client, name)
    record = state.load_project(project, ctx.warnings)
    newest = backup.latest(project, ctx.warnings)
    age = None if newest is None else _age_s(newest["created_at"])
    unrecorded = record is not None and record["sandbox_id"] is None
    details = _details(entry) if entry is not None and unrecorded else None
    presence.require(_question(project, newest, details))
    if record is None and not _interrupted(ctx, project, _RM, _UNSAFE):
        if entry is not None:
            raise _not_recorded(name)
        raise unknown(project)
    if not unrecorded:  # ``prepare`` refuses a sandbox without a recorded ID
        _settle(ctx, project, end.remaining())
    removed = _remove_confirmed(ctx, client, project, details, end)
    return {
        **_result(project, removed, newest["id"] if newest else None),
        "backup_age_s": age,
        "sandbox_details": details,
    }


_PROJECT = (contract.Option("--project", contract.Kind.PROJECT, required=True),)

COMMANDS = (
    contract.Command(
        name=_RM,
        handler=_remove,
        lock=contract.Lock.EXCLUSIVE,
        steps=_STEPS,
        options=_PROJECT,
        example=("--project", "t-1"),
        needs_project=True,
        uses_sandbox=True,
        recover=_recover,
        recovery_steps=("recover", "finish"),
    ),
    contract.Command(
        name=_RM,
        flag="--without-backup",
        handler=_remove_unsafe,
        lock=contract.Lock.EXCLUSIVE,
        steps=_UNSAFE_STEPS,
        options=_PROJECT,
        example=("--project", "t-1"),
        owner_only=True,  # asks for the owner before it says anything is unknown
    ),
)
