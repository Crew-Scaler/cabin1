"""``cabin1 restore`` (unit D4, owner only; design 10 and 11).

It restores the newest backup, or the one named with ``--backup``, into a new
sandbox. A sandbox that is still there is replaced, after its current files are
backed up. Recovery never finishes a restore: the owner runs it again, and it
uses the backup that the unfinished one noted.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

from typing import Any

from cabin1 import (
    backup,
    contract,
    create,
    defaults,
    execute,
    locks,
    operations,
    pending,
    presence,
    recovery,
    remove,
    sbx,
    state,
)

_STEPS = ("check", "save-current", "remove-old", "files", "finish")
# Prints one path if the project folder of a sandbox holds anything.
_ANY_FILE = ("find", ".", "-mindepth", "1", "-print", "-quit")


def _noted(ctx: contract.Context, project: str) -> str | None:
    """Return the backup of an unfinished restore that nobody works on."""
    found = [
        record["data"].get("backup")
        for record in operations.unfinished(project, ctx.warnings)
        if record["command"] == "restore" and not operations.is_live(record)
    ]
    items = [item for item in found if isinstance(item, str)]
    return items[-1] if items else None


def _newest(ctx: contract.Context, project: str) -> str | None:
    found = backup.latest(project, ctx.warnings)
    return None if found is None else found["id"]


def _source(
    ctx: contract.Context, project: str, wanted: str | None
) -> contract.BackupRecord:
    """Return the backup to restore."""
    found = None if wanted is None else backup.find(project, wanted, ctx.warnings)
    if found is None:
        which = f" {wanted}" if wanted else ""
        raise contract.CabinError(
            contract.Exit.NOT_FOUND,
            f"There is no backup{which} of project {project}.",
            next="cabin1 status --json",
        )
    return found


def _check_target(
    ctx: contract.Context,
    project: str,
    record: contract.ProjectRecord | None,
    entry: sbx.SandboxInfo,
) -> None:
    """Refuse to replace a sandbox that cannot be backed up as the project's."""
    name = contract.sandbox_name(project)
    if record is None or record["sandbox_id"] not in (None, entry.id):
        raise remove.another(name)
    if record["sandbox_id"] is None:
        raise contract.CabinError(
            contract.Exit.REFUSED,
            f"Sandbox {name} exists but its ID was never recorded; the owner removes "
            "it with `cabin1 rm --without-backup` first.",
            next=contract.ASK_OWNER,
        )
    defaults.require_ready(ctx, project)  # a blocked one is not started


def _save_current(
    ctx: contract.Context,
    client: sbx.Sbx,
    project: str,
    source: contract.BackupRecord,
) -> str | None:
    """Back up the files of the sandbox, if replacing it would lose any."""
    recovery.start_checked(ctx, project, False)
    done = client.probe(contract.sandbox_name(project), _ANY_FILE)
    # Only a clear answer says that it is empty.
    if done is not None and done.exit_code == 0 and not done.stdout:
        return None
    if backup.unchanged(ctx, project, source):
        return None
    return remove.verified_backup(ctx, project, "automatic")["id"]


def _replace(
    ctx: contract.Context,
    client: sbx.Sbx,
    project: str,
    source: contract.BackupRecord,
    there: bool,
) -> dict[str, Any]:
    """Make a new sandbox with the files of the backup."""
    name = contract.sandbox_name(project)
    record = state.load_project(project, ctx.warnings)
    old = record["sandbox_id"] if record else None
    with operations.operation(ctx, project, name, old) as operation:
        operation.note(backup=source["id"])  # before anything can prune it
        try:
            operation.step("check")
            operation.step("save-current")
            saved = _save_current(ctx, client, project, source) if there else None
        except contract.CabinError:
            # Nothing was removed, so there is nothing to finish. Only this record
            # goes: a normal end would drop those of interrupted restores too.
            # pylint: disable-next=protected-access
            operations._forget(project, operation.id)
            raise
        operation.step("remove-old")
        if there:
            remove.remove_sandbox(ctx, name, old)
        ctx.changing()
        pending.clear_pending_stops(project)
        # The new sandbox starts empty; the backup brings its own manifest.
        state.delete_record(contract.paths().seed_manifest(project))
        if record and record["sandbox_id"] is not None:
            # Only now: a sandbox that is there must keep its recorded ID.
            record["sandbox_id"] = None
            state.save_project(record)
        record = create.ensure_project(ctx, project)
        ctx.did_change()
        operation.step("files")
        recovery.start_checked(ctx, project, False)
        backup.restore_files(ctx, project, source)
        operation.step("finish")
        record["seed"] = source["seed"]
        state.save_project(record)
        if not recovery.stop_sandbox(ctx, name):
            raise contract.stuck(name)
    return {
        "project": project,
        "sandbox": name,
        "sandbox_id": record["sandbox_id"],
        "backup": source["id"],
        "saved": saved,
    }


def _replace_alone(
    ctx: contract.Context,
    project: str,
    source: contract.BackupRecord,
    end: contract.Deadline,
) -> dict[str, Any]:
    """Hold the project and a running place, and restore."""
    name = contract.sandbox_name(project)
    limits = state.load_limits()
    client = sbx.Sbx(limits)
    # Without any record it is not cabin1's, so it is not even stopped, which
    # taking the project alone would do.
    if operations.sandbox_entry(client, name) is not None:
        if state.load_project(project, ctx.warnings) is None:
            raise remove.another(name)
    with operations.using(ctx, project, ctx.command.lock, end.remaining()):
        # A backup made since the owner confirmed may have pruned it. From here
        # none can: the project is held, and the record of the restore notes it.
        source = _source(ctx, project, source["id"])
        entry = operations.sandbox_entry(client, name)
        if entry is not None:
            record = state.load_project(project, ctx.warnings)
            _check_target(ctx, project, record, entry)
        with locks.places(
            [name], limits.max_running, remove.running(client), end.remaining()
        ):
            detail: dict[str, Any] = {"backup": source["id"]}
            with execute.audited(ctx, project, detail):
                result = _replace(ctx, client, project, source, entry is not None)
                detail["saved"] = result["saved"]
    return result


def _restore(ctx: contract.Context) -> dict[str, Any]:
    """Run ``restore``."""
    project: str = ctx.args["project"]
    end = contract.Deadline.after(remove.wait_s(ctx, state.load_limits()))
    # An sbx that is missing, old or hanging, or a blocked host, ends here.
    defaults.require_ready(ctx, None)
    named = ctx.args.get("backup")
    noted = None if named else _noted(ctx, project)
    wanted = named or noted or _newest(ctx, project)
    shown = f"backup {wanted}" if wanted else "its newest backup"
    presence.require(f"restore project {project} from {shown}")
    source = _source(ctx, project, wanted)
    if noted:
        ctx.warn(f"Restoring backup {noted}, as the unfinished restore did.")
    backup.check(project, source)
    for message in recovery.prepare(ctx, project, end.remaining()):
        ctx.warn(message)
    return _replace_alone(ctx, project, source, end)


COMMANDS = (
    contract.Command(
        name="restore",
        handler=_restore,
        lock=contract.Lock.EXCLUSIVE,
        steps=_STEPS,
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--backup", contract.Kind.ID),
        ),
        example=("--project", "t-1"),
        owner_only=True,  # asks for the owner before it says anything is unknown
        uses_sandbox=True,
    ),
)
