"""``cabin1 create`` and package manager defaults (unit C6).

A project sandbox whose ID was never recorded is neither adopted nor removed
(design section 11). ``CHECKS`` blocks its project name until the owner decides;
its operation record is settled all the same, so that ``rm`` can remove it.
"""

from __future__ import annotations

import contextlib
import shutil
from collections.abc import Iterator
from typing import Any

from cabin1 import contract, defaults, locks, operations, recovery, sbx, state

# Defaults and not enforcement: code inside a sandbox can unset them. There is no
# uv cutoff date, because ``uv sync --locked`` would refuse the lockfile.
_PACKAGE_DEFAULTS = {
    "npm_config_ignore_scripts": "true",
    "npm_config_audit": "false",
    "npm_config_min_release_age": "3",
    "UV_PYTHON_DOWNLOADS": "never",
    "PIP_ONLY_BINARY": ":all:",
    "PIP_UPLOADED_PRIOR_TO": "P3D",
}
_GIB = 1024**3


def package_environment(kind: contract.SandboxKind) -> dict[str, str]:
    """Return the package manager defaults of design section 8.

    They are for project and install sandboxes; a test sandbox gets none.
    """
    if kind is contract.SandboxKind.TEST:
        return {}
    found = dict(_PACKAGE_DEFAULTS)
    if kind is contract.SandboxKind.INSTALL:
        found["UV_NO_BUILD"] = "1"  # it would also block local packages
    return found


# --- Small steps -------------------------------------------------------------


def _find(client: sbx.Sbx, name: str) -> sbx.SandboxInfo | None:
    return next((entry for entry in client.ls() if entry.name == name), None)


def _running(client: sbx.Sbx) -> list[str]:
    """Return the sandboxes that take a place, stuck ones included."""
    return [entry.name for entry in client.ls() if entry.status != "stopped"]


def _wait_s(ctx: contract.Context, limits: contract.Limits) -> float:
    wait = ctx.args.get("wait")
    return limits.lock_wait_s if wait is None else wait


def _check_disk(limits: contract.Limits) -> None:
    """Stop before data is added to a nearly full disk (design section 10)."""
    folder = contract.state_root()
    while not folder.exists():
        folder = folder.parent
    if shutil.disk_usage(folder).free < limits.min_free_disk_gib * _GIB:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"Less than {limits.min_free_disk_gib} GiB of host disk space is free.",
            next=contract.ASK_OWNER,
        )


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


def _taken(name: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.CONFLICT,
        f"Sandbox {name} exists and is not one that cabin1 recorded; it is neither "
        "adopted nor removed.",
        next=contract.ASK_OWNER,
    )


def _existing(
    name: str,
    record: contract.ProjectRecord | None,
    entry: sbx.SandboxInfo | None,
) -> contract.ProjectRecord | None:
    """Return the record of the project's sandbox, or None if one is to be made."""
    if entry is None:
        if record is None or record["sandbox_id"] is None:
            return None
        # Its files may be lost; an empty sandbox must not hide that.
        raise _refused(
            f"Sandbox {name} was removed outside cabin1; the owner restores it."
        )
    if record is not None and record["sandbox_id"] is None:
        # Its project name is blocked (design section 11), as recovery says too.
        raise _refused(
            f"Sandbox {name} exists but its ID was never recorded; it is neither "
            "adopted nor removed, and the owner decides."
        )
    if record is None or record["sandbox_id"] != entry.id:
        raise _taken(name)
    return record


def _new_record(project: str, limits: contract.Limits) -> contract.ProjectRecord:
    """Return the record of a sandbox that is about to be made."""
    return {
        "format": contract.FORMAT,
        "project": project,
        "sandbox": contract.sandbox_name(project),
        "sandbox_id": None,
        "created_at": contract.timestamp(),
        "image_digest": contract.image_pin().digest,
        "cpus": limits.cpus,
        "memory_gib": limits.memory_gib,
        "disk_gib": limits.disk_gib,
        "stuck": None,
        "seed": None,
        "last_install": None,
        "last_submit": None,
    }


def _save(ctx: contract.Context, record: contract.ProjectRecord) -> None:
    ctx.changing()
    state.save_project(record)
    ctx.did_change()


def _put_away(ctx: contract.Context, name: str) -> None:
    """Stop a new sandbox; the next command that needs it starts it."""
    if not recovery.stop_sandbox(ctx, name):
        raise contract.stuck(name)


@contextlib.contextmanager
def _audited(ctx: contract.Context, project: str) -> Iterator[None]:
    """Write the audit line of a creation that changed something."""
    try:
        yield
    except contract.CabinError as error:
        if ctx.changed is not contract.Changed.NO:
            state.audit("create", project, error.code, ctx.changed)
        raise
    state.audit("create", project, contract.Exit.OK, ctx.changed)


# --- Creating ----------------------------------------------------------------


def create_sandbox(
    ctx: contract.Context, name: str, project: str, kind: contract.SandboxKind
) -> str:
    """Create a project, install or test sandbox and return its ID.

    The caller holds the project and a place, and has recorded the name. A helper
    gets the image of its project, which has to be listed as the pinned or an
    earlier one, and it is checked here. The caller of a project sandbox records
    the ID before it checks anything, so that a refused sandbox is not an unknown
    one.
    """
    if kind is contract.SandboxKind.PROJECT:
        wanted = contract.sandbox_name(project)
    else:
        wanted = contract.helper_name(project, kind, name.rpartition("-")[2])
    if name != wanted:
        raise ValueError(f"{name!r} is not a {kind.value} sandbox of {project!r}")
    limits = state.load_limits()
    _check_disk(limits)
    pin = contract.image_pin()
    digest = pin.digest
    if kind is not contract.SandboxKind.PROJECT:
        record = state.load_project(project, ctx.warnings)
        if record:
            digest = record["image_digest"]
        if not pin.lists(digest):
            raise _refused(
                f"Project {project} has an image that is no longer listed, so no "
                "helper sandbox can be made for it."
            )
    client = sbx.Sbx(limits)
    if _find(client, name):
        raise _taken(name)
    ctx.changing()
    client.create(
        name,
        image=f"{pin.reference}@{digest}",
        cpus=limits.cpus,
        memory_gib=limits.memory_gib,
        disk_gib=limits.disk_gib,
        # A deny rule would beat the registry rules of an install sandbox.
        own_deny=kind is not contract.SandboxKind.INSTALL,
        environment=package_environment(kind),
    )
    ctx.did_change()
    entry = _find(client, name)
    if entry is None:
        raise contract.CabinError(
            contract.Exit.TEMPORARY,
            f"sbx does not list sandbox {name} that it just created.",
            next="cabin1 status --json",
            retryable=True,
        )
    if kind is not contract.SandboxKind.PROJECT:
        if (client.inspect(name) or {}).get("image_digest") != digest:
            raise _refused(f"Sandbox {name} does not use the image of its project.")
    return entry.id


def _new_project(
    ctx: contract.Context, project: str, wait_s: float
) -> contract.ProjectRecord:
    """Create the sandbox of a project that has none.

    ``ctx`` is one of ``create``, and the caller holds the project alone.
    """
    limits = state.load_limits()
    _check_disk(limits)
    defaults.require_ready(ctx, project)
    client = sbx.Sbx(limits)
    name = contract.sandbox_name(project)
    refusal: contract.CabinError | None = None
    with locks.places([name], limits.max_running, lambda: _running(client), wait_s):
        with _audited(ctx, project):
            with operations.operation(ctx, project, name, None) as operation:
                operation.step("record")
                record = _new_record(project, limits)
                _save(ctx, record)
                operation.step("create")
                ident = create_sandbox(ctx, name, project, contract.SandboxKind.PROJECT)
                operation.step("record-id")
                record["sandbox_id"] = ident
                _save(ctx, record)
                operation.step("verify")
                try:
                    defaults.require_ready(ctx, project)
                except contract.CabinError as error:
                    if error.code is not contract.Exit.REFUSED:
                        raise
                    refusal = error  # a result, not an interruption
                _put_away(ctx, name)
            if refusal:
                raise refusal
    return record


def ensure_project(ctx: contract.Context, project: str) -> contract.ProjectRecord:
    """Return the project with its sandbox, creating it if it is missing.

    The caller holds the project alone. A sandbox is made as ``create`` makes it,
    with an operation record of ``create``, whose recovery settles it.
    """
    limits = state.load_limits()
    name = contract.sandbox_name(project)
    record = _existing(
        name,
        state.load_project(project, ctx.warnings),
        _find(sbx.Sbx(limits), name),
    )
    if record:
        return record
    own = contract.Context(COMMANDS[0], {"project": project}, ctx.warnings)
    try:
        return _new_project(own, project, _wait_s(ctx, limits))
    finally:
        if own.changed is not contract.Changed.NO:
            ctx.changing()
        if own.changed is contract.Changed.YES:
            ctx.did_change()


# --- The command -------------------------------------------------------------


def differences(
    record: contract.ProjectRecord, limits: contract.Limits | None
) -> list[str]:
    """Say how a new sandbox would differ from the recorded one.

    A sandbox with a difference is stale. Without ``limits``, when they cannot be
    known, only the image is compared.
    """
    pairs: list[tuple[str, object, object]] = [
        ("image", record["image_digest"], contract.image_pin().digest)
    ]
    if limits is not None:
        pairs += [
            ("CPU limit", record["cpus"], limits.cpus),
            ("memory limit", record["memory_gib"], limits.memory_gib),
            ("disk size", record["disk_gib"], limits.disk_gib),
        ]
    return [what for what, has, wanted in pairs if has != wanted]


def _check_existing(
    ctx: contract.Context, client: sbx.Sbx, record: contract.ProjectRecord
) -> None:
    """Check an existing sandbox; an earlier image alone only makes it stale.

    It is earlier if it still is the recorded one and the pin has moved since.
    Other commands go on refusing it.
    """
    try:
        defaults.require_ready(ctx, record["project"])
    except contract.CabinError as error:
        checks = {found["check"] for found in error.data.get("findings", [])}
        if checks != {"image"} or record["image_digest"] == contract.image_pin().digest:
            raise
        seen = client.inspect(record["sandbox"]) or {}
        if seen.get("image_digest") != record["image_digest"]:
            raise


def _create(ctx: contract.Context) -> dict[str, Any]:
    project = ctx.args["project"]
    name = contract.sandbox_name(project)
    limits = state.load_limits()
    end = contract.Deadline.after(_wait_s(ctx, limits))
    _check_disk(limits)
    for message in recovery.prepare(ctx, project, end.remaining()):
        ctx.warn(message)
    client = sbx.Sbx(limits)
    # Without any record it is not cabin1's, so it is not even stopped, which
    # taking the project alone would do. Look after ``prepare``, which rebuilds
    # a damaged record.
    if _find(client, name) and state.load_project(project, ctx.warnings) is None:
        raise _taken(name)
    with operations.using(ctx, project, ctx.command.lock, end.remaining()):
        record = _existing(
            name, state.load_project(project, ctx.warnings), _find(client, name)
        )
        created = record is None
        stale: list[str] = []
        if record is None:
            record = _new_project(ctx, project, end.remaining())
        else:
            ctx.step("record")
            _check_existing(ctx, client, record)
            stale = differences(record, limits)
    if stale:
        ctx.warn(
            f"The sandbox of project {project} is stale: a new one would differ in "
            f"{', '.join(stale)}."
        )
    return {
        "project": project,
        "sandbox": name,
        "sandbox_id": record["sandbox_id"],
        "created": created,
        "stale": bool(stale),
    }


# --- Recovery and checks -----------------------------------------------------


def begin_recovery(
    ctx: contract.Context, operation: contract.OperationRecord
) -> tuple[str, contract.ProjectRecord | None]:
    """Mark the step; return the project of the record and its own record."""
    ctx.step("recover")
    project = operation["project"]
    return project, state.load_project(project, ctx.warnings)


def _make_again(
    ctx: contract.Context, project: str, remove: bool, limits: contract.Limits
) -> None:
    """Replace an incomplete or missing sandbox; it holds no project files yet."""
    # Nothing is removed that cannot be made again now.
    defaults.require_ready(ctx, None)
    _check_disk(limits)
    client = sbx.Sbx(limits)
    name = contract.sandbox_name(project)
    with locks.places(
        [name], limits.max_running, lambda: _running(client), limits.lock_wait_s
    ):
        with _audited(ctx, project):
            if remove:
                ctx.changing()
                client.remove(name)
                ctx.did_change()
            ctx.step("recreate")
            record = _new_record(project, limits)
            _save(ctx, record)
            ident = create_sandbox(ctx, name, project, contract.SandboxKind.PROJECT)
            record["sandbox_id"] = ident
            _save(ctx, record)
            _put_away(ctx, name)


def _recover(ctx: contract.Context, operation: contract.OperationRecord) -> list[str]:
    """Settle an interrupted ``create`` (design section 11)."""
    project, record = begin_recovery(ctx, operation)
    if record is None:
        return []  # stopped before the name was recorded, so nothing was made
    limits = state.load_limits()
    name = contract.sandbox_name(project)
    entry = _find(sbx.Sbx(limits), name)
    if record["sandbox_id"] is None:
        if entry is None:
            return [f"The interrupted create of project {project} made no sandbox."]
        return [
            f"Sandbox {name} exists, but cabin1 did not record its ID; it is neither "
            "adopted nor removed, and the owner decides."
        ]
    if entry is not None:
        if entry.id != record["sandbox_id"]:
            return [f"Sandbox {name} is not the one cabin1 created; it was left."]
        complete = entry.status in ("running", "stopped")
        # A sandbox that is being made has the current image, not an earlier one.
        current = record["image_digest"] == contract.image_pin().digest
        if complete and current and not defaults.sandbox_findings(ctx, name):
            return [f"The sandbox of project {project} is complete and was kept."]
    _make_again(ctx, project, entry is not None, limits)
    return [
        f"The sandbox of project {project} was incomplete or missing and was "
        "created again."
    ]


def _unrecorded(ctx: contract.Context) -> list[contract.Finding]:
    """Report project sandboxes whose ID cabin1 did not record (T-63)."""
    found = []
    for entry in sbx.Sbx(state.load_limits()).ls():
        project = contract.project_of(entry.name)
        if project is None or entry.name != contract.sandbox_name(project):
            continue
        # A live ``create`` is about to record it. Look at this before the record.
        records = operations.unfinished(project, ctx.warnings)
        if any(operations.is_live(record) for record in records):
            continue
        message = (
            f"Sandbox {entry.name} exists, but cabin1 did not record its ID; the "
            "owner decides."
        )
        try:
            recorded = state.load_project(project, ctx.warnings)
        except contract.CabinError as error:
            message = error.message  # blocks this project, not every project
        else:
            if recorded and recorded["sandbox_id"] is not None:
                continue
        found.append(
            contract.Finding(
                "sandbox-unrecorded",
                contract.Effect.BLOCKED,
                message,
                sandbox=entry.name,
                project=project,
            )
        )
    return found


CHECKS = (_unrecorded,)

COMMANDS = (
    contract.Command(
        name="create",
        handler=_create,
        lock=contract.Lock.EXCLUSIVE,
        steps=("record", "create", "record-id", "verify"),
        options=(contract.Option("--project", contract.Kind.PROJECT, required=True),),
        example=("--project", "t-1"),
        uses_sandbox=True,
        recover=_recover,
        recovery_steps=("recover", "recreate"),
        unrepeatable=("record-id",),  # T-63: the sandbox exists without an ID
    ),
)
