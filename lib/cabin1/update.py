"""``cabin1 setup --update-sbx`` (unit D4, owner only; design section 3).

An update of sbx cannot be undone, so it goes ahead only if no sandbox runs and
every project has a checked backup of its current files. Sandboxes outside
cabin1 have none; the owner confirms them. sbx is never downgraded and the
daemon is never restarted.

Only an sbx that cabin1 installed from its release is updated. The download and
its checks are those of ``setup``.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
# The download, unpacking and linking of ``setup`` are used as they are.
# pylint: disable=protected-access
from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from cabin1 import (
    contract,
    defaults,
    doctor,
    locks,
    operations,
    presence,
    recovery,
    remove,
    sbx,
    setup,
    state,
)

_STEPS = ("check", "backup", "replace", "verify")


def _needs_owner(message: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.PREREQUISITE, message, next=contract.ASK_OWNER
    )


def _in_use(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.CONFLICT, message, next=contract.ASK_OWNER)


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


# --- What is there ------------------------------------------------------------


def _projects(ctx: contract.Context) -> dict[str, contract.ProjectRecord]:
    """Return the records of all projects; an unreadable one stops the update."""
    found = {}
    for project in state.list_projects():
        record = state.load_project(project, ctx.warnings)
        if record is not None:
            found[project] = record
    return found


def _outside(
    projects: dict[str, contract.ProjectRecord], entries: list[sbx.SandboxInfo]
) -> list[str]:
    """Return the sandboxes that are not cabin1's, which cannot be backed up.

    Install and test sandboxes of a project hold nothing of their own.
    """
    found = []
    for entry in entries:
        record = projects.get(contract.project_of(entry.name) or "")
        if record is not None:
            if entry.name != record["sandbox"]:
                continue
            if record["sandbox_id"] in (None, entry.id):
                continue
        found.append(entry.name)
    return sorted(found)


def _check_versions(
    ctx: contract.Context, installed: str, release: setup.SbxRelease
) -> None:
    """Refuse a downgrade and an sbx that cabin1 did not install."""
    store = setup.data_dir() / "sbx"
    known = [p.name for p in store.glob("*") if re.fullmatch(r"[\d.]+", p.name)]
    record = setup.install_record(ctx.warnings) or {}
    known.append(str(record.get("sbx", {}).get("version", "0")))
    newest = max(known, key=contract.version_tuple)
    if contract.version_tuple(newest) > contract.version_tuple(release.version):
        raise _needs_owner(
            f"sbx {newest} was installed before; cabin1 never installs an older "
            "version."
        )
    link, found = setup.bin_dir() / "sbx", setup.which("sbx")
    ours = (
        link.is_symlink()
        and link.resolve().is_relative_to(store.resolve())
        and found is not None
        and Path(found).resolve() == link.resolve()
    )
    if not ours:
        raise _needs_owner(
            f"sbx {installed} at {found} was not installed by cabin1; the owner "
            "updates it the way it was installed."
        )


def _check_stopped(
    projects: dict[str, contract.ProjectRecord], entries: list[sbx.SandboxInfo]
) -> None:
    """Require that nothing runs and that every project can be backed up."""
    busy = sorted(entry.name for entry in entries if entry.status != "stopped")
    if busy:
        raise _in_use(
            f"sbx is not updated while sandboxes run: {', '.join(busy)}; stop them "
            "first."
        )
    names = {entry.name for entry in entries}
    for record in projects.values():
        if record["sandbox_id"] is None and record["sandbox"] in names:
            raise _refused(
                f"Sandbox {record['sandbox']} exists but its ID was never recorded, "
                "so it cannot be backed up; the owner removes it first."
            )


# --- Backups ------------------------------------------------------------------


def _back_up(
    ctx: contract.Context,
    project: str,
    limits: contract.Limits,
    end: contract.Deadline,
) -> str | None:
    """Return a checked backup of a project's files; None if it has none now."""
    record = state.load_project(project, ctx.warnings)
    if record is None:
        return None
    name = record["sandbox"]
    client = sbx.Sbx(limits)
    entry = operations.sandbox_entry(client, name)
    if entry is None or entry.id != record["sandbox_id"]:
        ctx.warn(
            f"Project {project} has no sandbox of its own, so there are no current "
            "files to back up."
        )
        return None
    with locks.places(
        [name], limits.max_running, remove.running(client), end.remaining()
    ):
        defaults.require_ready(ctx, project)  # a blocked one is not started
        recovery.start_checked(ctx, project, False)
        item = remove.verified_backup(ctx, project, "automatic")["id"]
        if not recovery.stop_sandbox(ctx, name):
            raise contract.stuck(name)
    return item


# --- Replacing sbx ------------------------------------------------------------


@contextlib.contextmanager
def _nothing_runs(limits: contract.Limits, end: contract.Deadline) -> Any:
    """Take every running place, so that no sandbox runs or is started."""
    names = [f"update-sbx-{number}" for number in range(limits.max_running)]
    client = sbx.Sbx(limits)
    held = locks.places(
        names, limits.max_running, remove.running(client), end.remaining()
    )
    try:
        held.__enter__()
    except contract.CabinError as error:
        if error.code is not contract.Exit.CONFLICT:
            raise
        raise _in_use("sbx is not updated while a sandbox runs.") from error
    try:
        yield
    finally:
        held.__exit__(None, None, None)


def _check_nothing_new(
    ctx: contract.Context,
    limits: contract.Limits,
    held: list[str],
    confirmed: list[str],
) -> None:
    """Require that nothing was made that has no backup and was not confirmed.

    The caller has every running place, so nothing is made any more. ``held`` are
    the projects that the update holds and backs up.
    """
    entries = sbx.Sbx(limits).ls()
    projects = _projects(ctx)
    made = sorted(set(projects) - set(held))
    if made:
        raise _in_use(
            f"Projects were created meanwhile and have no backup: {', '.join(made)}; "
            "run the update again."
        )
    new = sorted(set(_outside(projects, entries)) - set(confirmed))
    if new:
        raise _in_use(f"Sandboxes appeared that were not confirmed: {', '.join(new)}.")


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _replace(
    ctx: contract.Context,
    release: setup.SbxRelease,
    held: list[str],
    confirmed: list[str],
    limits: contract.Limits,
    end: contract.Deadline,
) -> None:
    """Download and check the release, then link it in place of the old one."""
    store = setup.data_dir() / "sbx"
    # Left by a run that was killed; only ``setup``, which is locked out, makes them.
    for left in store.glob(".staging-*"):
        shutil.rmtree(left, ignore_errors=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=store))
    try:
        digest = setup._download(release, staging)
        app = setup._unpack(release, staging)
        folder = store / release.version
        ready = staging / "ready"
        ready.mkdir()
        os.rename(app, ready / release.app)
        with _nothing_runs(limits, end):
            _check_nothing_new(ctx, limits, held, confirmed)
            ctx.changing()
            # Left by a run that was cut off before the link: nothing uses it.
            if folder.exists():
                shutil.rmtree(folder)
            os.rename(ready, folder)
            record = setup.install_record(ctx.warnings) or {"format": contract.FORMAT}
            record["sbx"] = {"version": release.version, "sha256": digest}
            state.write_record(contract.paths().install_record, record)
            setup._link(folder / release.app / release.binary, setup.bin_dir() / "sbx")
            ctx.did_change()
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _verify(
    ctx: contract.Context,
    projects: list[str],
    limits: contract.Limits,
    end: contract.Deadline,
) -> str | None:
    """Run ``doctor`` and start one project; return its name."""
    findings = doctor.findings(ctx)
    host = []
    for finding in findings:
        of_host = finding.project is None and finding.sandbox is None
        if of_host and finding.effect is contract.Effect.BLOCKED:
            host.append(finding)
        else:
            ctx.warn(finding.message)
    if host:
        required = any(f.check in doctor.REQUIREMENTS for f in host)
        raise contract.CabinError(
            contract.Exit.PREREQUISITE if required else contract.Exit.REFUSED,
            f"sbx was updated, but doctor reports: {host[0].message}",
            next=contract.ASK_OWNER,
            data={"findings": [setup.finding_json(f) for f in host]},
        )
    if not projects:
        return None
    project = projects[0]
    name = contract.sandbox_name(project)
    with locks.places(
        [name], limits.max_running, remove.running(sbx.Sbx(limits)), end.remaining()
    ):
        recovery.start_checked(ctx, project, False)
        if not recovery.stop_sandbox(ctx, name):
            raise contract.stuck(name)
    return project


def _update_all(
    ctx: contract.Context,
    release: setup.SbxRelease,
    projects: list[str],
    confirmed: list[str],
    limits: contract.Limits,
) -> tuple[dict[str, str], str | None]:
    """Back up every project, replace sbx and check; hold all projects."""
    end = contract.Deadline.after(limits.lock_wait_s)
    with contextlib.ExitStack() as held:
        for project in projects:
            held.enter_context(
                operations.using(ctx, project, contract.Lock.EXCLUSIVE, end.remaining())
            )
        ctx.step("backup")
        backups = {}
        for project in projects:
            item = _back_up(ctx, project, limits, end)
            if item:
                backups[project] = item
        ctx.step("replace")
        _replace(ctx, release, projects, confirmed, limits, end)
        ctx.step("verify")
        checked = _verify(ctx, sorted(backups), limits, end)
    return backups, checked


def _update_locked(
    ctx: contract.Context,
    release: setup.SbxRelease,
    installed: str,
    outside: list[str],
    entries: list[sbx.SandboxInfo],
) -> tuple[dict[str, str], str | None]:
    """Under the lock of ``setup``: check what is there, then update."""
    limits = state.load_limits()
    projects = _projects(ctx)
    path = contract.paths().locks / "setup.lock"
    with locks.file_lock(path, limits.lock_wait_s) as held:
        if not held:
            raise _in_use("Another cabin1 setup is running.")
        ctx.step("check")
        _check_versions(ctx, installed, release)
        _check_stopped(projects, entries)
        code = contract.Exit.ERROR
        try:
            done = _update_all(ctx, release, sorted(projects), outside, limits)
            code = contract.Exit.OK
        except contract.CabinError as error:
            code = error.code
            raise
        finally:
            if ctx.changed is not contract.Changed.NO:
                detail = {"from": installed, "to": release.version}
                state.audit(ctx.command.label, None, code, ctx.changed, detail)
    return done


def _update(ctx: contract.Context) -> dict[str, Any]:
    """Run ``setup --update-sbx``."""
    client = sbx.Sbx(state.load_limits())
    # What the owner is shown; an sbx that is missing or hangs ends here.
    installed = client.version()
    entries = client.ls()
    release = setup.release_for_host(setup.load_policy())
    if release is None:
        raise _needs_owner("This cabin1 names no sbx release for this host.")
    outside = _outside(_projects(ctx), entries)
    shown = ", ".join(outside) or "none"
    presence.require(
        f"update sbx {installed} to {release.version}; sandboxes outside cabin1, "
        f"which have no backup: {shown}"
    )
    data: dict[str, Any] = {
        "updated": False,
        "from": installed,
        "to": installed,
        "outside": outside,
        "backups": {},
        "checked_project": None,
    }
    current = contract.version_tuple(installed)
    if current >= contract.version_tuple(release.version):
        ctx.step("check")
        return data
    backups, checked = _update_locked(ctx, release, installed, outside, entries)
    data.update(updated=True, to=release.version, backups=backups)
    data["checked_project"] = checked
    return data


COMMANDS = (
    contract.Command(
        name="setup",
        flag="--update-sbx",
        handler=_update,
        lock=contract.Lock.NONE,
        steps=_STEPS,
        options=(),
        example=(),
        owner_only=True,
    ),
)
