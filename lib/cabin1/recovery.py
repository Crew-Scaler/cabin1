"""``cabin1 stop`` and ``repair``, idle stop, damaged records (unit C9).

``prepare`` fixes the "Repaired" problems of design section 6 and the due stops
of one project; ``repair`` does the same on request and says what only the owner
can fix. Other modules add repairs by declaring ``REPAIRS``.

A project sandbox is repaired only if its ID is the recorded one. An install
sandbox is removed only if cabin1 recorded its name and no running operation
names it; the name is kept until the sandbox is gone. One in no record is only
reported. Project sandboxes are never removed.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from cabin1 import contract, defaults, execute, locks, operations, sbx, state, worker

# --- Sandboxes ---------------------------------------------------------------


def _client() -> sbx.Sbx:
    return sbx.Sbx(state.load_limits())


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


def _entry(client: sbx.Sbx, name: str) -> sbx.SandboxInfo | None:
    return next((entry for entry in client.ls() if entry.name == name), None)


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


def _keep_name(ctx: contract.Context, name: str) -> None:
    """Keep the name of an install sandbox until that sandbox is gone.

    A failure, as with a full disk, must keep no sandbox from being stopped or
    removed, so it is only said.
    """
    path = defaults.kept_file(name)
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
    for record in operations.unfinished(project, ctx.warnings):
        text = json.dumps([record["sandbox"], record["data"]])
        for found in re.findall(r'"(cabin1-[a-z0-9.-]+)"', text):
            if sbx.is_install_name(found):
                _keep_name(ctx, found)


def stop_sandbox(ctx: contract.Context, name: str) -> bool:
    """Stop a sandbox and record a stuck one. False if it is stuck.

    True also for a sandbox that does not exist. A settle stops the sandbox of a
    project before it recovers, so the recorded helper names are kept here.
    """
    _keep_names(ctx, name)
    client = sbx.Sbx(_limits(ctx))
    entry = _entry(client, name)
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


def _stop_or_pend(ctx: contract.Context, project: str, reason: str) -> bool:
    """Stop the project's sandbox and clear its pending stops.

    A stop that does not finish is recorded as pending, and False returned.
    """
    if not stop_sandbox(ctx, contract.sandbox_name(project)):
        execute.record_pending_stop(project, reason)
        return False
    execute.clear_pending_stops(project)
    return True


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


def _holder(ctx: contract.Context) -> contract.Active:
    return {"id": contract.new_id(), "command": ctx.command.label, "deadline": None}


# --- Damaged records ---------------------------------------------------------


def _backups(project: str, warnings: list[str]) -> list[contract.BackupRecord]:
    """Return the readable backup records, oldest first."""
    found = []
    for path in (contract.paths().project(project) / "backups").glob("*.json"):
        if not contract.valid_id(path.stem):
            continue
        try:
            record = state.read_record(path, warnings)
        except state.Damaged as error:
            warnings.append(error.message)
            continue
        if record is not None:
            found.append(cast(contract.BackupRecord, record))
    return sorted(found, key=lambda record: str(record.get("created_at")))


def _number(settings: dict[str, Any], name: str, default: int) -> int:
    value = settings.get(name)
    whole = isinstance(value, int) and not isinstance(value, bool)
    return cast(int, value) if whole else default


def _seed(value: Any) -> contract.SeedInfo | None:
    keys = ("repo", "ref", "commit")
    if isinstance(value, dict) and all(isinstance(value.get(k), str) for k in keys):
        return cast(contract.SeedInfo, value)
    return None


def _candidate(ctx: contract.Context, project: str) -> contract.ProjectRecord | None:
    """Return a record for the sandbox, if a host record holds its ID."""
    name = contract.sandbox_name(project)
    limits = state.load_limits()
    entry = _entry(sbx.Sbx(limits), name)
    if entry is None:
        return None
    backups = [
        backup
        for backup in _backups(project, ctx.warnings)
        if backup.get("sandbox_id") == entry.id
    ]
    operated = any(
        record.get("sandbox") == name and record.get("sandbox_id") == entry.id
        for record in operations.unfinished(project, ctx.warnings)
    )
    if not backups and not operated:
        return None
    latest: dict[str, Any] = dict(backups[-1]) if backups else {}
    settings = latest.get("settings")
    settings = settings if isinstance(settings, dict) else {}
    return {
        "format": contract.FORMAT,
        "project": project,
        "sandbox": name,
        "sandbox_id": entry.id,
        "created_at": entry.created_at,
        "image_digest": contract.image_pin().digest,
        "cpus": _number(settings, "cpus", limits.cpus),
        "memory_gib": _number(settings, "memory_gib", limits.memory_gib),
        "disk_gib": _number(settings, "disk_gib", limits.disk_gib),
        "stuck": None,
        "seed": _seed(latest.get("seed")),
        "last_install": None,
        "last_submit": None,
    }


def rebuild_project(
    ctx: contract.Context, project: str
) -> contract.ProjectRecord | None:
    """Rebuild a damaged record from host records; None if nothing proves it.

    The sandbox is taken over only if an operation record or a backup holds its
    ID and its settings pass the checks of section 6.
    """
    record = _candidate(ctx, project)
    if record is None:
        return None
    ctx.changing()
    # The checks read the record, so it is written first and withdrawn if they
    # fail. The damaged copies stay, so the record then counts as damaged again.
    state.save_project(record)
    passed = False
    try:
        findings = defaults.sandbox_findings(ctx, record["sandbox"])
        passed = all(f.effect is not contract.Effect.BLOCKED for f in findings)
    finally:
        if not passed:
            contract.paths().project_record(project).unlink(missing_ok=True)
    if not passed:
        return None
    ctx.did_change()
    ctx.warn(f"The damaged record of project {project} was rebuilt from host records.")
    return record


def _record(ctx: contract.Context, project: str) -> contract.ProjectRecord | None:
    """Return the record of a project, rebuilt if it is damaged."""
    try:
        return state.load_project(project, ctx.warnings)
    except state.Damaged:
        record = rebuild_project(ctx, project)
        if record is None:
            raise
        return record


# --- Lost jobs ---------------------------------------------------------------


def _job_files(project: str) -> Iterator[Path]:
    folder = contract.paths().project(project) / "jobs"
    for path in sorted(folder.glob("*.json")):
        if contract.valid_id(path.stem):
            yield path


def _jobs(ctx: contract.Context, project: str) -> Iterator[contract.JobRecord]:
    """Return the readable jobs, as ``worker.job`` sees them."""
    for path in _job_files(project):
        try:
            record = worker.job(project, path.stem, ctx.warnings)
        except contract.CabinError as error:
            ctx.warn(error.message)  # one unreadable job hides no other
            continue
        if record is not None:
            yield record


def _unwritten(ctx: contract.Context, project: str) -> list[contract.JobRecord]:
    """Return the lost jobs that are still recorded as running."""
    found = []
    for record in _jobs(ctx, project):
        if record["state"] != contract.JobState.LOST.value:
            continue
        path = contract.paths().job(project, record["id"])
        written = state.read_record(path, ctx.warnings)
        if written and written["state"] == contract.JobState.RUNNING.value:
            found.append(record)
    return found


def _lost_jobs(
    ctx: contract.Context,
    record: contract.ProjectRecord,
    wait_s: float,
) -> list[str]:
    """Write ``lost`` for jobs whose worker is gone, with the sandbox stopped."""
    project, name = record["project"], record["sandbox"]
    if not _unwritten(ctx, project):
        return []
    done = []
    with locks.project_lock(project, contract.Lock.EXCLUSIVE, wait_s, _holder(ctx)):
        lost = _unwritten(ctx, project)  # another command may have been faster
        if not lost:
            return []
        entry = _entry(_client(), name)
        if entry and entry.id == record["sandbox_id"]:
            running = entry.status != "stopped"
            if not _stop_or_pend(ctx, project, "A job was lost."):
                raise contract.stuck(name)
            if running:
                done.append(f"Sandbox {name} was stopped: a job was lost.")
        for job in lost:
            path = contract.paths().job(project, job["id"])
            job["ended_at"] = contract.timestamp()
            ctx.changing()
            state.write_record(path, job)
            ctx.did_change()
            for suffix in (".lock", ".cancel"):
                path.with_suffix(suffix).unlink(missing_ok=True)
            done.append(
                f"Job {job['id']} of project {project} is lost: its worker ended."
            )
    return done


# --- Leftover install sandboxes ----------------------------------------------


def _close_leftover(ctx: contract.Context, client: sbx.Sbx, name: str) -> str:
    """Stop an install sandbox that could not be deleted and close its network."""
    problems = []
    try:
        if not stop_sandbox(ctx, name):
            problems.append(contract.stuck(name).message)
    except contract.CabinError as error:
        problems.append(error.message)
    try:
        rules = [r for r in client.policy_rules(name) if sbx.of_sandbox(r, name)]
        for rule in rules:
            if rule["decision"] == "allow" and rule["resource_type"] in (
                "network",
                "http",
            ):
                for resource in rule["resources"]:
                    if resource != "**":  # the deny rule below beats it
                        client.remove_rule(name, resource)
                        ctx.did_change()
        if not any(sbx.is_own_deny(rule, name) for rule in rules):
            client.deny_all(name)
            ctx.did_change()
    except contract.CabinError as error:
        problems.append(error.message)
    text = (
        f"Leftover install sandbox {name} could not be deleted; it is never started "
        "again, and a later command tries again."
    )
    return " ".join([text, *problems])


def _delete_leftover(ctx: contract.Context, client: sbx.Sbx, name: str) -> str:
    """Delete an install sandbox without starting it (design section 8)."""
    _keep_name(ctx, name)  # for later commands, if the delete fails
    ctx.changing()
    try:
        client.remove(name)
    except contract.CabinError as error:
        if error.code not in (contract.Exit.REFUSED, contract.Exit.TEMPORARY):
            raise
        return _close_leftover(ctx, client, name)
    ctx.did_change()
    return f"Leftover install sandbox {name} was deleted."


def _forget_gone(ctx: contract.Context, client: sbx.Sbx, project: str | None) -> None:
    """Drop the kept names of install sandboxes that are really gone."""
    pattern = f"{project or '*'}/installs/*.json"
    kept = [
        path
        for path in contract.paths().projects.glob(pattern)
        if sbx.is_install_name(path.stem)
    ]
    if not kept:
        return
    # A record may name a sandbox that is not created yet. Read the records
    # before the listing, so that a name they no longer hold is settled by then.
    records = json.dumps(
        [[r["sandbox"], r["data"]] for r in operations.unfinished(None, ctx.warnings)]
    )
    there = {entry.name for entry in client.ls()}
    for path in kept:
        if path.stem not in there and json.dumps(path.stem) not in records:
            state.delete_record(path)


def _leftovers(
    ctx: contract.Context, project: str | None
) -> tuple[list[str], list[str]]:
    """Delete the leftover install sandboxes of a project, or of all projects.

    Return what was done, and the install sandboxes left to the owner.
    """
    client = _client()
    installs = [
        entry.name
        for entry in client.ls()
        if sbx.is_install_name(entry.name)
        and project in (None, contract.project_of(entry.name))
    ]
    done, left = [], []
    if installs:
        found = {f.sandbox: f for f in defaults.global_findings(ctx)}
        for name in installs:
            finding = found.get(name)
            if finding is None:
                continue  # a running operation names it
            if finding.check == "leftover-install":
                done.append(_delete_leftover(ctx, client, name))
            elif finding.check == "unrecorded-install":
                left.append(finding.message)
    _forget_gone(ctx, client, project)
    return done, left


# --- The sandbox of a project ------------------------------------------------


def _exposure(ctx: contract.Context, client: sbx.Sbx, project: str) -> list[str]:
    """Stop an exposed sandbox at once and put back a missing deny rule.

    With its ``**`` deny rule, kit allow rules are blocked as well.
    """
    name = contract.sandbox_name(project)
    reasons = defaults.exposed(ctx, name)
    if not reasons:
        return []
    done = []
    why = " ".join(finding.message for finding in reasons)
    entry = _entry(client, name)
    if entry and entry.status != "stopped":
        if not _stop_or_pend(ctx, project, why):
            raise _refused(
                f"Sandbox {name} is exposed and stuck; the owner has to run "
                "`sbx daemon restart`."
            )
        done.append(f"Sandbox {name} was stopped at once. {why}")
    if any(finding.check == "own-deny-rule" for finding in reasons):
        ctx.changing()
        client.deny_all(name)
        ctx.did_change()
        done.append(f"The deny rule of sandbox {name} was put back.")
    return done


def _pending(
    ctx: contract.Context, project: str, wait_s: float, on_request: bool
) -> list[str]:
    """Carry out a pending stop, if it may be done now (design 11)."""
    if execute.pending_stop(project) is None:
        return []
    name = contract.sandbox_name(project)
    if on_request:  # ``repair`` never waits for it
        if locks.holders(project):
            ctx.warn(f"A stop of sandbox {name} is pending until running work ends.")
            return []
        wait_s = 0
    elif ctx.command.lock is contract.Lock.JOB:
        # No new job starts before the stop, which never ends a running one:
        # wait for that job first, or give up with exit code 5.
        with locks.project_lock(project, contract.Lock.JOB, wait_s, _holder(ctx)):
            pass
    # False beside a job: exec and cp keep working until it ends.
    if not execute.settle_pending_stop(ctx, project, wait_s):
        return []
    return [f"Sandbox {name} was stopped: a stop was pending."]


def _seconds_since(text: object) -> float | None:
    """Return the age of a time that sbx reports, or None if it is not one."""
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return contract.clock().now() - moment.timestamp()


def _idle(ctx: contract.Context, client: sbx.Sbx, project: str) -> list[str]:
    """Stop a sandbox that runs with no session or job for too long (D-7)."""
    name = contract.sandbox_name(project)
    entry = _entry(client, name)
    if entry is None or entry.status != "running":
        return []
    age = _seconds_since(entry.raw.get("last_used_at"))
    limit = client.limits.idle_stop_s
    if age is None or age < limit:
        return []
    try:
        with locks.project_lock(project, contract.Lock.EXCLUSIVE, 0, _holder(ctx)):
            seen = client.inspect(name)
            if seen is None or seen.get("sessions"):
                return []
            if not _stop_or_pend(ctx, project, "The sandbox was idle."):
                raise contract.stuck(name)
    except contract.CabinError as error:
        if error.code is not contract.Exit.CONFLICT:
            raise
        return []  # work is running: it is not idle
    return [
        f"Sandbox {name} was stopped: it had no session or job for {limit} seconds."
    ]


def _sandbox(
    ctx: contract.Context,
    record: contract.ProjectRecord,
    wait_s: float,
    on_request: bool,
) -> tuple[list[str], list[str]]:
    """Repair the sandbox of a project; return what was done and what is left.

    Raises for a problem that keeps every command from using the sandbox and
    that the checks of section 6 do not report: an unrecorded ID, a stuck
    sandbox.
    """
    project, name = record["project"], record["sandbox"]
    client = _client()
    entry = _entry(client, name)
    if record["sandbox_id"] is None:
        if entry is None or locks.holders(project):
            return [], []  # nothing is there yet, or ``create`` is at work
        raise _refused(
            f"Sandbox {name} exists but its ID was never recorded; it is neither "
            "adopted nor removed, and the owner decides."
        )
    if entry is None:
        if locks.holders(project):
            return [], []
        return [], [
            f"Sandbox {name} was removed outside cabin1 or cannot be loaded; the "
            "owner restores a backup."
        ]
    if entry.id != record["sandbox_id"]:
        return [], [f"Sandbox {name} is not the one cabin1 created; it is left alone."]
    done = []
    if record["stuck"]:
        if not _stop_or_pend(ctx, project, "The sandbox was stuck."):
            raise contract.stuck(name)
        done.append(f"The stop of stuck sandbox {name} was completed.")
    done += _exposure(ctx, client, project)
    done += _pending(ctx, project, wait_s, on_request)
    done += _idle(ctx, client, project)
    if not on_request:
        return done, []  # the command checks the sandbox itself
    return done, [
        finding.message
        for finding in defaults.sandbox_findings(ctx, name)
        if finding.effect is contract.Effect.BLOCKED
    ]


def _fix_project(
    ctx: contract.Context, project: str, wait_s: float, on_request: bool
) -> tuple[list[str], list[str]]:
    """Write lost jobs and repair the sandbox of one project."""
    record = _record(ctx, project)
    if record is None:
        return [], []
    done = _lost_jobs(ctx, record, wait_s)
    more, left = _sandbox(ctx, record, wait_s, on_request)
    return done + more, left


def _others(ctx: contract.Context, project: str | None) -> list[str]:
    """Run the ``REPAIRS`` that other modules declare."""
    return [
        message
        for repairs in contract.declared("REPAIRS")
        for repair in repairs
        for message in repair(ctx, project)
    ]


def _audit(
    ctx: contract.Context,
    project: str | None,
    code: contract.Exit,
    detail: dict[str, Any],
) -> None:
    if ctx.changed is not contract.Changed.NO:
        state.audit(ctx.command.label, project, code, ctx.changed, detail)


def prepare(ctx: contract.Context, project: str, wait_s: float) -> list[str]:
    """Fix the "Repaired" problems of section 6 and due stops of a project.

    Commands that use the sandbox call this first, without holding the project;
    it reports what it did.
    """
    done = operations.settle(ctx, project, wait_s)
    done += _leftovers(ctx, project)[0]
    done += _fix_project(ctx, project, wait_s, False)[0]
    done += _others(ctx, project)
    if done:
        _audit(ctx, project, contract.Exit.OK, {"repaired": done})
    return done


# --- cabin1 stop -------------------------------------------------------------


def _known(ctx: contract.Context, project: str) -> bool:
    """Tell whether cabin1 recorded the project, readable or not."""
    return project in state.list_projects() or bool(
        operations.unfinished(project, ctx.warnings)
    )


def _unknown(project: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.NOT_FOUND,
        f"There is no project {project}.",
        next="cabin1 status --json",
    )


def _cancel(ctx: contract.Context, project: str) -> list[str]:
    """Ask the workers to end their jobs; return the job IDs."""
    try:
        asked = worker.cancel(project, ctx.warnings)
    except contract.CabinError as error:
        # A damaged configuration or job record: ask without waiting.
        ctx.warn(error.message)
        asked = []
        for record in _jobs(ctx, project):
            if record["state"] == contract.JobState.RUNNING.value:
                path = contract.paths().job(project, record["id"])
                path.with_suffix(".cancel").touch(mode=0o600)
                asked.append(record["id"])
    if asked:
        ctx.did_change()
    return asked


def _stop_command(ctx: contract.Context) -> dict[str, Any]:
    """End what runs in a project and stop its sandbox. Never waits."""
    project: str = ctx.args["project"]
    name = contract.sandbox_name(project)
    if not _known(ctx, project):
        raise _unknown(project)
    ctx.step("cancel")
    cancelled = _cancel(ctx, project)
    detail = {"cancelled": cancelled}
    ctx.step("stop")
    if not stop_sandbox(ctx, name):
        execute.record_pending_stop(project, "`cabin1 stop` could not stop it.")
        _audit(ctx, project, contract.Exit.REFUSED, detail)
        raise contract.stuck(name)
    ctx.step("clear")
    execute.clear_pending_stops(project)
    _audit(ctx, project, contract.Exit.OK, detail)
    return {"project": project, "sandbox": name, "cancelled": cancelled}


# --- cabin1 repair -----------------------------------------------------------


@contextlib.contextmanager
def _collected(left: list[contract.CabinError]) -> Iterator[None]:
    """Keep a problem for the owner, so that the other repairs still happen."""
    try:
        yield
    except contract.CabinError as error:
        kept = (contract.Exit.REFUSED, contract.Exit.ERROR)
        if not isinstance(error, state.Damaged) and error.code not in kept:
            raise
        left.append(error)


def _projects(ctx: contract.Context) -> list[str]:
    """Return the projects with a record or an unfinished operation."""
    operated = [r["project"] for r in operations.unfinished(None, ctx.warnings)]
    return sorted({*state.list_projects(), *operated})


def _strangers(wanted: str | None) -> list[contract.CabinError]:
    """Report sandboxes with a project's name that cabin1 has no record of."""
    recorded = set(state.list_projects())
    found = []
    for entry in _client().ls():
        project = contract.project_of(entry.name)
        if project is None or entry.name != contract.sandbox_name(project):
            continue
        if wanted not in (None, project) or project in recorded:
            continue
        if not locks.holders(project):
            found.append(
                _refused(
                    f"Sandbox {entry.name} has a cabin1 name but no record; it is "
                    "left to the owner."
                )
            )
    return found


def _repair_all(
    ctx: contract.Context,
    wanted: str | None,
    wait_s: float,
    done: list[str],
    left: list[contract.CabinError],
) -> None:
    projects = _projects(ctx) if wanted is None else [wanted]
    ctx.step("settle")
    for project in projects:
        with _collected(left):
            done += operations.settle(ctx, project, wait_s)
    ctx.step("repair")
    with _collected(left):
        deleted, unrecorded = _leftovers(ctx, wanted)
        done += deleted
        left += [_refused(message) for message in unrecorded]
    for project in projects:
        with _collected(left):
            fixed, open_problems = _fix_project(ctx, project, wait_s, True)
            done += fixed
            left += [_refused(message) for message in open_problems]
    left += _strangers(wanted)
    with _collected(left):
        done += _others(ctx, wanted)


def _repair_command(ctx: contract.Context) -> dict[str, Any]:
    """Settle interrupted work and repair what section 6 lists as repaired."""
    wanted: str | None = ctx.args.get("project")
    limits = state.load_limits()
    wait_s = ctx.args.get("wait")
    wait_s = limits.lock_wait_s if wait_s is None else wait_s
    if wanted is not None and not _known(ctx, wanted):
        names = [entry.name for entry in sbx.Sbx(limits).ls()]
        if not any(contract.project_of(name) == wanted for name in names):
            raise _unknown(wanted)
    done: list[str] = []
    left: list[contract.CabinError] = []
    try:
        _repair_all(ctx, wanted, wait_s, done, left)
    except contract.CabinError as error:
        _audit(ctx, wanted, error.code, {"repaired": done})
        raise
    code = left[0].code if left else contract.Exit.OK
    _audit(ctx, wanted, code, {"repaired": done})
    if not left:
        return {"project": wanted, "repaired": done}
    message = left[0].message
    if len(left) > 1:
        message = f"{message.rstrip('.')} (problems for the owner: {len(left)})."
    raise contract.CabinError(
        code,
        message,
        next=contract.ASK_OWNER,
        changed=left[0].changed,
        data={
            "project": wanted,
            "repaired": done,
            "left_to_owner": [error.message for error in left],
        },
    )


COMMANDS = (
    contract.Command(
        name="stop",
        handler=_stop_command,
        lock=contract.Lock.NONE,
        steps=("cancel", "stop", "clear"),
        options=(contract.Option("--project", contract.Kind.PROJECT, required=True),),
        example=("--project", "t-1"),
        needs_project=True,
    ),
    contract.Command(
        name="repair",
        handler=_repair_command,
        lock=contract.Lock.AS_NEEDED,
        steps=("settle", "repair"),
        options=(contract.Option("--project", contract.Kind.PROJECT),),
        example=("--project", "t-1"),
        needs_project=True,
    ),
)
