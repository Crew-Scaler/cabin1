"""``cabin1 run`` and ``cabin1 job`` (unit C8).

``run`` leaves the locks, the checks and the job itself to the worker. ``job``
reads host records only: it never waits for the project and writes no job. A
job whose worker is gone is written down as ``lost`` by the recovery of ``run``,
which the next command that uses the sandbox carries out.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import json
import re
import shlex
import shutil
from collections.abc import Mapping, Sequence
from typing import Any

from cabin1 import contract, execute, state, worker

_GIB = 2**30


def _limits(ctx: contract.Context) -> contract.Limits:
    """Return the limits, or the shipped ones if the owner's cannot be used.

    Only for looking and settling, which have to work also then.
    """
    try:
        return state.load_limits()
    except contract.CabinError as error:
        problem = error.message
    except OSError as error:
        problem = f"{contract.paths().config} cannot be read: {error.strerror}."
    ctx.warn(f"The shipped limits are used. {problem}")
    text = (contract.share_dir() / "limits.json").read_text("utf-8")
    return contract.Limits.from_json(json.loads(text))


# --- What is shown of a job -------------------------------------------------


def _summary(record: contract.JobRecord) -> dict[str, Any]:
    """Return what says which job this is and how it stands."""
    return {
        "id": record["id"],
        "kind": record["kind"],
        "state": record["state"],
        "task": record["task"],
        "argv": record["argv"],
        "created_at": record["created_at"],
        "ended_at": record["ended_at"],
        "deadline": record["deadline_at"],
        "timeout_s": record["timeout_s"],
        "exit_code": record["exit_code"],
        "message": record["message"],
    }


def _without_started(errors: str, sandbox: str) -> str:
    """Remove the line that sbx prints first when it had to start the sandbox."""
    line = rf"\A[ \t]*\u2713 sandbox {re.escape(sandbox)} \u2014 started\n"
    return re.sub(line, "", errors)


def _full(record: contract.JobRecord, limits: contract.Limits) -> dict[str, Any]:
    """Return the summary with output, and what a task left in ``data``."""
    project = record["project"]
    out, err, cut = worker.output(project, record["id"], limits.output_bytes)
    if record["kind"] == contract.JobKind.RUN.value:
        err = _without_started(err, contract.sandbox_name(project))
    truncated = cut or record["truncated"]  # also what was cut on the host
    found = {**_summary(record), "stdout": out, "stderr": err, "truncated": truncated}
    data = dict(record["data"])
    for name in ("error", "warnings"):
        if name in data:
            found[name] = data.pop(name)
    if data:
        found["data"] = data
    return found


def describe(ctx: contract.Context, record: contract.JobRecord) -> dict[str, Any]:
    """Return state and capped output of a job for the JSON result."""
    return _full(record, _limits(ctx))


def _look_command(project: str, job_id: str, limits: contract.Limits) -> str:
    """Return the command that waits for a job."""
    wait = limits.job_wait_max_s
    return f"cabin1 job --project {project} --id {job_id} --wait {wait} --json"


def _cleanup(ctx: contract.Context, project: str) -> dict[str, bool]:
    """Say that a stop of the sandbox is pending, if one is (design 11)."""
    try:
        pending = execute.pending_stop(project)
    except contract.CabinError as error:
        ctx.warn(f"It is not known whether a stop is pending. {error.message}")
        return {}
    return {"cleanup_pending": True} if pending else {}


# --- The commands -----------------------------------------------------------


def _unknown(project: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.NOT_FOUND,
        f"There is no project {project}.",
        next=contract.ASK_OWNER,
    )


def _require_project(ctx: contract.Context, project: str) -> None:
    if state.load_project(project, ctx.warnings) is None:
        raise _unknown(project)


def _require_disk(limits: contract.Limits) -> None:
    """Refuse to add data below the disk threshold (design 10)."""
    free = shutil.disk_usage(contract.paths().root).free
    if free < limits.min_free_disk_gib * _GIB:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"Only {free // _GIB} GiB of disk space is free, and a job needs "
            f"{limits.min_free_disk_gib} GiB.",
            next=contract.ASK_OWNER,
        )


def _too_long(project: str, maximum: int, argv: Sequence[str]) -> contract.CabinError:
    """Refuse a ``--timeout`` above the configured job timeout."""
    again = ["cabin1", "run", "--project", project, "--timeout", str(maximum)]
    return contract.CabinError(
        contract.Exit.INVALID,
        f"--timeout may be at most {maximum} seconds, the configured job_timeout_s.",
        next=shlex.join([*again, "--", *argv]),
    )


def _run(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    # Before the worker, which would make lock files for an unknown project. The
    # record is not read here: the worker's ``prepare`` rebuilds a damaged one.
    if project not in state.list_projects():
        raise _unknown(project)
    limits = state.load_limits()
    timeout_s: int = ctx.args["timeout"] or limits.job_timeout_s
    if timeout_s > limits.job_timeout_s:
        raise _too_long(project, limits.job_timeout_s, ctx.args["argv"])
    _require_disk(limits)
    record = worker.start(
        ctx,
        project,
        contract.JobKind.RUN,
        timeout_s=timeout_s,
        argv=ctx.args["argv"],
    )
    return {
        "job": _summary(record),
        "next": _look_command(project, record["id"], limits),
        **_cleanup(ctx, project),
    }


def _job(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    try:
        _require_project(ctx, project)
    except state.Damaged as error:
        ctx.warn(error.message)  # job results stay readable (design 11)
    ctx.step("read")
    limits = _limits(ctx)
    wait: int | None = ctx.args["wait"]
    if ctx.args["list"]:
        if wait is not None:
            ctx.warn("--wait is for one job, with --id; the list was not waited for.")
        found = [_summary(record) for record in worker.jobs(project, ctx.warnings)]
        return {"jobs": found, **_cleanup(ctx, project)}
    wait_s = min(wait or 0, limits.job_wait_max_s)
    record = worker.wait(project, ctx.args["id"], wait_s, ctx.warnings)
    result = {"job": _full(record, limits), **_cleanup(ctx, project)}
    if record["state"] == contract.JobState.RUNNING.value:
        result["next"] = _look_command(project, record["id"], limits)
    return result


# --- Recovery ---------------------------------------------------------------


def _write_lost(ctx: contract.Context, project: str, job_id: str) -> bool:
    """Write down that a job is lost, if its worker did not record its end."""
    found = worker.job(project, job_id, ctx.warnings)
    if found is None:
        return False
    path = contract.paths().job(project, job_id)
    # ``worker.job`` reports lost, without an end, what is recorded as running.
    unwritten = (
        found["state"] == contract.JobState.LOST.value and found["ended_at"] is None
    )
    if unwritten:
        limit = _limits(ctx).output_bytes
        outputs = [
            contract.paths().job_output(project, job_id, stream)
            for stream in ("stdout", "stderr")
        ]
        ctx.changing()
        state.write_record(
            path,
            {
                **found,
                "ended_at": contract.timestamp(),
                "truncated": found["truncated"]
                or any(
                    item.stat().st_size > limit for item in outputs if item.exists()
                ),
            },
        )
        ctx.did_change()
    # The files that only a live job needs.
    for suffix in (".cancel", ".cut", ".lock"):
        path.with_suffix(suffix).unlink(missing_ok=True)
    return unwritten


def _recover_run(ctx: contract.Context, record: contract.OperationRecord) -> list[str]:
    """Settle an interrupted ``run``; its sandbox is stopped by now (design 11)."""
    ctx.step("lost")
    project = record["project"]
    job_id: Any = record["data"].get("job")
    noted = isinstance(job_id, str) and contract.valid_id(job_id)
    if noted and _write_lost(ctx, project, job_id):
        return [
            f"Job {job_id} of project {project} is lost: its worker ended without "
            "recording a result. Its output is kept and the sandbox was stopped."
        ]
    return [
        f"An interrupted `run` of project {project} was settled and the sandbox "
        "was stopped."
    ]


def _id_or_list(args: Mapping[str, Any]) -> str | None:
    if (args["id"] is None) != args["list"]:
        return "Give either --id or --list."
    return None


_PROJECT = contract.Option("--project", contract.Kind.PROJECT, required=True)

COMMANDS = (
    contract.Command(
        name="run",
        handler=_run,
        lock=contract.Lock.JOB,
        steps=("record", "start"),
        options=(
            _PROJECT,
            contract.Option("--timeout", contract.Kind.INT, minimum=1),
        ),
        example=("--project", "t-1", "--", "true"),
        argv=True,
        needs_project=True,
        uses_sandbox=True,
        recover=_recover_run,
        recovery_steps=("lost",),
    ),
    contract.Command(
        name="job",
        handler=_job,
        lock=contract.Lock.NONE,
        steps=("read",),
        options=(
            _PROJECT,
            contract.Option("--id", contract.Kind.ID),
            contract.Option("--list", contract.Kind.SWITCH),
            # Waiting ends at job_wait_max_s, also for a larger value.
            contract.Option("--wait", contract.Kind.INT),
        ),
        example=("--project", "t-1", "--list"),
        needs_sbx=False,  # host records stay readable
        needs_project=True,
        check=_id_or_list,
    ),
)
