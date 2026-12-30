"""``cabin1 seed`` (unit D2, design 10 "Seeding" and 11).

The command leaves the work to a worker job. The task fetches the approved
repository on the host, checks the commit with the publishing rules, copies the
files into a staging folder beside the project folder in the sandbox, reads them
back and moves the folder into place in one step. The project folder is the
working directory of ``sbx exec``, as for ``cp``. Nothing of Git and none of the
host's credentials enters the sandbox.

The seed is written into the project record just before the move, so that no
filled project is without it. Recovery takes it back if the files did not arrive,
and otherwise makes the backup that the seed still lacks.

``load_manifest`` is for the units that read the seed manifest.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from cabin1 import (
    backup,
    contract,
    copy,
    execute,
    locks,
    manifest,
    operations,
    paths,
    recovery,
    repos,
    sbx,
    state,
    worker,
)

_TASK = "seed"
# Beside the project folder, so that one rename puts the files in place.
_STAGE = "../.cabin1-seed"
# How the steps that may leave something in the sandbox are called.
_IN_SANDBOX = ("copy", "verify", "move", "backup")
_GIB = 2**30
# How much longer than its job the command waits for the worker to record it.
_SPARE_S = 30
_SHOWN = 100
_STATUS = "cabin1 status --json"
_LINK = "120000"

# The three scripts run with the Python of the sandbox image, isolated (-I).
# _LOOK removes a staging folder and says with its status whether there was one
# and whether the project folder holds anything.
_FULL, _STAGED, _STAGED_FULL, _DIFFERS = 44, 45, 46, 47
_LOOK = f"""
import os, shutil, sys
stage = sys.argv[1]
staged = os.path.lexists(stage)
if os.path.isdir(stage) and not os.path.islink(stage):
    shutil.rmtree(stage)
elif staged:
    os.remove(stage)
full = bool(os.listdir("."))
if staged:
    sys.exit({_STAGED_FULL} if full else {_STAGED})
sys.exit({_FULL} if full else 0)
"""
# Reads what has to be there from stdin: {{path: [mode, object]}}.
_VERIFY = f"""
import hashlib, json, os, sys
stage, algorithm = os.fsencode(sys.argv[1]), sys.argv[2]
def name_of(path, mode):
    digest = hashlib.new(algorithm)
    if mode == "120000":
        data = os.readlink(path)
        digest.update(b"blob %d\\0" % len(data) + data)
        return digest.hexdigest()
    with open(path, "rb") as content:
        digest.update(b"blob %d\\0" % os.fstat(content.fileno()).st_size)
        while data := content.read(1 << 20):
            digest.update(data)
    return digest.hexdigest()
found = {{}}
for folder, folders, files in os.walk(stage):
    for name in folders + files:
        path = os.path.join(folder, name)
        if os.path.islink(path):
            mode = "120000"
        elif os.path.isfile(path):
            mode = "100755" if os.stat(path).st_mode & 0o100 else "100644"
        else:
            continue
        key = os.path.relpath(path, stage).decode("utf-8", "surrogateescape")
        found[key] = [mode, name_of(path, mode)]
sys.exit(0 if found == json.load(sys.stdin) else {_DIFFERS})
"""
# A folder can be renamed over an empty one only, so nothing is ever overwritten.
_MOVE = f"""
import os, stat, sys
stage, target = sys.argv[1], os.getcwd()
os.chmod(stage, stat.S_IMODE(os.stat(target).st_mode))
try:
    os.rename(stage, target)
except OSError:
    if os.listdir(target):
        sys.exit({_FULL})
    raise
"""


def _refused(message: str, **data: Any) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.REFUSED, message, next=contract.ASK_OWNER, data=data
    )


def _temporary(
    message: str, changed: contract.Changed | None = None
) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.TEMPORARY,
        message,
        next=_STATUS,
        retryable=True,
        changed=changed,
    )


def _repeatable(error: contract.CabinError) -> contract.CabinError:
    """A cut-off seed is safe to repeat: 10, as 11 is for the user's commands."""
    if error.code is not contract.Exit.CUT_OFF:
        return error
    return _temporary("The seed was cut off; run it again.", error.changed)


def _not_empty(project: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.CONFLICT,
        f"Project {project} is not empty; seed only fills an empty project.",
        next=execute.look(project),
    )


def _host_files(project: str) -> Path:
    """Where the files of a seed wait on the host."""
    return contract.paths().project(project) / "seed-files"


# --- The sandbox -------------------------------------------------------------


@contextlib.contextmanager
def _sandbox(ctx: contract.Context, project: str) -> Iterator[None]:
    """Reserve a place and have the stopped sandbox started and checked."""
    limits = state.load_limits()
    client = sbx.Sbx(limits)
    wait = ctx.args.get("wait")

    def running() -> list[str]:
        return [box.name for box in client.ls() if box.status != "stopped"]

    with locks.places(
        [contract.sandbox_name(project)],
        limits.max_running,
        running,
        limits.lock_wait_s if wait is None else wait,
    ):
        recovery.start_checked(ctx, project, False)
        yield


def _script(
    ctx: contract.Context,
    project: str,
    args: tuple[str, ...],
    answers: tuple[int, ...] = (),
    stdin: BinaryIO | None = None,
) -> int:
    """Run a script in the project folder; return 0 or one of ``answers``."""
    done = execute.run_inside(
        ctx,
        contract.sandbox_name(project),
        ["python3", "-I", "-c", *args],
        state.load_limits().job_timeout_s,
        stdin,
    )
    if done.timed_out or done.exit_code not in (0, *answers):
        on_error = execute.look(project)
        execute.require_success(done, on_error, on_error)
    return done.exit_code


def _look(ctx: contract.Context, project: str) -> int:
    answers = (_FULL, _STAGED, _STAGED_FULL)
    return _script(ctx, project, (_LOOK, _STAGE), answers)


# --- The commit --------------------------------------------------------------


def _manifest(
    info: contract.SeedInfo, listing: bytes, read: Callable[[str], bytes]
) -> manifest.Manifest:
    return manifest.from_tree(info, listing, read, manifest.excluded_names())


def _sizes(listing: bytes) -> dict[str, int]:
    """Return the size of each file and link of ``git ls-tree -r -z -l``."""
    found = {}
    for record in listing.split(b"\0")[:-1]:
        meta, _, path = record.partition(b"\t")
        size = meta.split()[-1]
        if size != b"-":
            found[path.decode("utf-8", "surrogateescape")] = int(size)
    return found


def _check_limits(
    found: manifest.Manifest, sizes: Mapping[str, int], limits: contract.Limits
) -> None:
    """Refuse what could not be copied out again."""
    seeded = found.seeded()
    most = limits.copy_out_max_entries
    if paths.tree_size((item.path for item in seeded), most) > most:
        raise _refused(f"The commit has more than copy_out_max_entries ({most}).")
    deepest = limits.copy_out_max_depth
    longest = limits.copy_out_max_path_bytes
    for item in seeded:
        if len(item.path.split("/")) > deepest:
            raise _refused(f"A path is deeper than copy_out_max_depth ({deepest}).")
        length = len(item.path.encode("utf-8", "surrogateescape"))
        if item.mode == _LINK:
            length = max(length, sizes[item.path])
        if length > longest:
            raise _refused(
                f"A path or link is longer than copy_out_max_path_bytes ({longest})."
            )
    total = limits.copy_out_max_bytes
    if sum(sizes[item.path] for item in seeded) > total:
        raise _refused(f"The files are more than copy_out_max_bytes ({total} bytes).")


def _check_names(found: manifest.Manifest, read: Callable[[str], bytes]) -> None:
    """Apply the publishing rules of names and links (design 12, point 2)."""
    entries = []
    wrong = []
    for item in found.seeded():
        parts = item.path.split("/")
        if "." in parts or "" in parts:
            wrong.append(paths.Problem(item.path, "not a name"))
        elif any(ord(letter) < 32 or ord(letter) == 127 for letter in item.path):
            wrong.append(paths.Problem(item.path, "control character in the name"))
        link = item.mode == _LINK
        target = read(item.blob).decode("utf-8", "surrogateescape") if link else ""
        entries.append(paths.Entry(item.path, "symlink" if link else "file", target))
    wrong += paths.problems(entries)
    if wrong:
        shown = [
            {
                "path": one.path.encode("utf-8", "backslashreplace").decode()[:300],
                "reason": one.reason,
            }
            for one in wrong[:_SHOWN]
        ]
        raise _refused(
            f"The commit is refused: {shown[0]['path']!r} ({shown[0]['reason']}).",
            problems=shown,
        )


def _write_files(found: manifest.Manifest, folder: Path) -> list[str]:
    """Write the files of a checked commit into an empty host folder."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(mode=0o700)
    links = []
    with repos.blobs(found.repo) as read:
        for item in found.seeded():
            target = folder / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            content = read(item.blob)
            if item.mode == _LINK:
                links.append((target, content))
                continue
            target.write_bytes(content)
            target.chmod(0o755 if int(item.mode, 8) & 0o111 else 0o644)
    for target, content in links:  # last, so that nothing is written through one
        os.symlink(os.fsdecode(content), target)
    return [item.path for item in found.seeded()]


def load_manifest(ctx: contract.Context, project: str) -> manifest.Manifest:
    """Return the seed manifest of a project; rebuild a lost one from the mirror."""
    record = state.load_project(project, ctx.warnings)
    info = record["seed"] if record else None
    if info is None:
        raise contract.CabinError(
            contract.Exit.NOT_FOUND,
            f"Project {project} has not been seeded.",
            next=_STATUS,
        )
    found = manifest.load(project, ctx.warnings)
    if found and (found.repo, found.commit) == (info["repo"], info["commit"]):
        return found
    timeout_s = state.load_limits().job_timeout_s
    listing = repos.listing(info["repo"], info["commit"], timeout_s)
    with repos.blobs(info["repo"]) as read:
        found = _manifest(info, listing, read)
    ctx.changing()
    manifest.save(project, found)
    ctx.did_change()
    ctx.warn(f"The seed manifest of project {project} was rebuilt from the mirror.")
    return found


# --- The task of the worker --------------------------------------------------


class _Seed:
    """One seed, in the thread of the worker's job."""

    def __init__(
        self,
        ctx: contract.Context,
        job: contract.JobRecord,
        operation: operations.Operation,
    ) -> None:
        self.ctx = ctx
        self.job = job
        self.project = job["project"]
        self.operation = operation
        self.touched = False  # something may be left in the sandbox

    def step(self, name: str) -> None:
        """Record a step; go on only if the job is not being ended."""
        self.operation.step(name)
        if self.job.get("stopped"):  # set by the worker before it stops
            raise _temporary("The seed was stopped; run it again.")

    def record(self) -> contract.ProjectRecord:
        """Return the project record as it is now."""
        found = state.load_project(self.project, self.ctx.warnings)
        if found is None:
            raise contract.CabinError(
                contract.Exit.NOT_FOUND,
                f"There is no project {self.project}.",
                next=_STATUS,
            )
        return found

    def run(self) -> dict[str, Any]:
        """Fetch, check and fill; return the result of the command."""
        self.step("fetch")
        limits = state.load_limits()
        repo = repos.lookup(self.job["data"]["repo"], self.ctx.warnings)
        info = repos.fetch(repo, self.job["data"]["ref"], limits.job_timeout_s)
        listing = repos.listing(repo.name, info["commit"], limits.job_timeout_s)
        with repos.blobs(repo.name) as read:
            found = _manifest(info, listing, read)
            _check_limits(found, _sizes(listing), limits)
            _check_names(found, read)
        with _sandbox(self.ctx, self.project):
            self.fill(info, found)
        return {
            **info,
            "files": len(found.seeded()),
            "skipped": [
                {"path": item.path, "reason": item.skipped} for item in found.skipped()
            ],
        }

    def fill(self, info: contract.SeedInfo, found: manifest.Manifest) -> None:
        """Copy the files into the empty project, unless they are there."""
        before = self.record()["seed"]
        if _look(self.ctx, self.project) in (_FULL, _STAGED_FULL):
            was = (before["repo"], before["commit"]) if before else None
            if was != (info["repo"], info["commit"]):
                raise _not_empty(self.project)
            if manifest.load(self.project, self.ctx.warnings) is None:
                manifest.save(self.project, found)
            return  # a finished seed of this commit: nothing to change
        detail = {"repo": info["repo"], "commit": info["commit"]}
        with execute.audited(self.ctx, self.project, detail):
            self.send(found)
            self.move(info, found)
            self.step("backup")
            backup.create(self.ctx, self.project, "seed")

    def send(self, found: manifest.Manifest) -> None:
        """Copy into the staging folder and read back."""
        folder = _host_files(self.project)
        names = _write_files(found, folder)
        self.step("copy")
        self.touched = True
        sandbox = contract.sandbox_name(self.project)
        copy.send_files(self.ctx, sandbox, folder, names, PurePosixPath(_STAGE))
        self.step("verify")
        wanted = {item.path: [item.mode, item.blob] for item in found.seeded()}
        for item in wanted.values():
            if item[0] != _LINK:  # old trees hold other modes
                item[0] = "100755" if int(item[0], 8) & 0o111 else "100644"
        algorithm = "sha256" if len(found.commit) == 64 else "sha1"
        given = io.BytesIO(json.dumps(wanted).encode("ascii"))
        args = (_VERIFY, _STAGE, algorithm)
        if _script(self.ctx, self.project, args, (_DIFFERS,), given):
            raise _temporary(
                "The files that arrived in the sandbox differ from the commit; "
                "nothing was put into the project."
            )

    def move(self, info: contract.SeedInfo, found: manifest.Manifest) -> None:
        """Record the seed, then put the files into place in one step."""
        record = self.record()
        manifest.save(self.project, found)
        self.operation.note(seed=info)
        record["seed"] = info
        state.save_project(record)
        self.step("move")
        if _script(self.ctx, self.project, (_MOVE, _STAGE), (_FULL,)):
            record["seed"] = None  # the files did not arrive
            state.save_project(record)
            raise _not_empty(self.project)


def _task(ctx: contract.Context, job: contract.JobRecord) -> int:
    """Carry out one seed job."""
    project = job["project"]
    record = state.load_project(project, ctx.warnings)
    sandbox_id = record["sandbox_id"] if record else None
    refused = None
    name = contract.sandbox_name(project)
    with operations.operation(ctx, project, name, sandbox_id) as operation:
        operation.note(job=job["id"])
        work = _Seed(ctx, job, operation)
        try:
            job["data"]["result"] = work.run()
        except contract.CabinError as error:
            if work.touched:  # the record stays, so that the sandbox is cleared
                raise _repeatable(error) from error
            refused = _repeatable(error)  # a result, not an interruption
        finally:
            shutil.rmtree(_host_files(project), ignore_errors=True)
    if refused:
        raise refused
    return 0


# --- Recovery ----------------------------------------------------------------


def _recover(ctx: contract.Context, operation: contract.OperationRecord) -> list[str]:
    """Settle an interrupted ``seed``; its sandbox is stopped (design 11)."""
    ctx.step("recover")
    project = operation["project"]
    shutil.rmtree(_host_files(project), ignore_errors=True)
    done = f"The interrupted seed of project {project} was settled."
    record = state.load_project(project, ctx.warnings)
    if record is None or operation["step"] not in _IN_SANDBOX:
        return [done]
    name = contract.sandbox_name(project)
    entry = operations.sandbox_entry(sbx.Sbx(state.load_limits()), name)
    if entry is None or entry.id != record["sandbox_id"]:
        return [f"{done} Sandbox {name} is gone or not cabin1's; it was left alone."]
    noted = operation["data"].get("seed")
    with _sandbox(ctx, project):
        found = _look(ctx, project)
        if noted and state.load_project(project, ctx.warnings) is not None:
            _settle_move(ctx, project, noted, found == _FULL)
        if not recovery.stop_sandbox(ctx, name):
            raise contract.stuck(name)
    return [done]


def _settle_move(
    ctx: contract.Context, project: str, noted: Any, arrived: bool
) -> None:
    """Keep the recorded seed only if its files are in the project."""
    record = state.load_project(project, ctx.warnings)
    if record is None or record["seed"] != noted:
        return
    if not arrived:
        record["seed"] = None
        ctx.changing()
        state.save_project(record)
        ctx.did_change()
        return
    try:
        backup.create(ctx, project, "seed")
    except contract.CabinError as error:
        # The files are in place; a failing backup must not block the project.
        ctx.warn(
            f"The seed state of project {project} was not backed up: {error.message} "
            f"`cabin1 backup --project {project}` makes a backup."
        )


# --- The command -------------------------------------------------------------


def _require_disk(limits: contract.Limits) -> None:
    """Refuse to add data below the disk threshold (design 10)."""
    free = shutil.disk_usage(contract.paths().root).free
    if free < limits.min_free_disk_gib * _GIB:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"Less than {limits.min_free_disk_gib} GiB of host disk space is free.",
            next=contract.ASK_OWNER,
        )


def _failure(record: contract.JobRecord) -> contract.CabinError:
    """Return the error of a seed job that did not succeed."""
    project, job_id = record["project"], record["id"]
    look = f"cabin1 job --project {project} --id {job_id} --json"
    ended = record["state"]
    message = record["message"] or "The seed did not succeed."
    if ended == contract.JobState.TIMED_OUT.value:
        return contract.CabinError(contract.Exit.TIMEOUT, message, next=look)
    if ended == contract.JobState.RUNNING.value:
        return contract.CabinError(
            contract.Exit.TIMEOUT, "The seed still runs.", next=look
        )
    if ended != contract.JobState.FAILED.value:  # cancelled or lost
        return _temporary(f"{message} Run seed again.")
    if record.get("stopped"):  # the exposure check ended it
        return _refused(message)
    fields = record["data"].get("error")
    if not fields:
        return contract.CabinError(contract.Exit.ERROR, message, next=look)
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


def _command(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    # Before the worker, which would make files for an unknown project.
    if project not in state.list_projects():
        raise contract.CabinError(
            contract.Exit.NOT_FOUND, f"There is no project {project}.", next=_STATUS
        )
    repos.lookup(ctx.args["repo"], ctx.warnings)
    limits = state.load_limits()
    _require_disk(limits)
    try:
        record = worker.start(
            ctx,
            project,
            contract.JobKind.SEED,
            timeout_s=limits.job_timeout_s,
            task=_TASK,
            data={"repo": ctx.args["repo"], "ref": ctx.args["ref"]},
        )
    except contract.CabinError as error:  # such as a worker that died
        raise _repeatable(error) from error
    wait_s = limits.job_timeout_s + limits.stop_timeout_s + _SPARE_S
    record = worker.wait(project, record["id"], wait_s, ctx.warnings)
    ctx.warnings.extend(record["data"].get("warnings", []))
    if record["state"] != contract.JobState.SUCCEEDED.value:
        raise _failure(record)
    return {"project": project, "job": record["id"], **record["data"]["result"]}


def _check_ref(args: Mapping[str, Any]) -> str | None:
    ref = args["ref"]
    problem = None if ref is None else repos.ref_problem(ref)
    return f"Invalid input: --ref {problem}." if problem else None


TASKS = {_TASK: _task}

COMMANDS = (
    contract.Command(
        name="seed",
        handler=_command,
        lock=contract.Lock.EXCLUSIVE,
        steps=("fetch", *_IN_SANDBOX),
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--repo", contract.Kind.ID, required=True),
            contract.Option("--ref"),
        ),
        example=("--project", "t-1", "--repo", "demo"),
        needs_project=True,
        uses_sandbox=True,
        check=_check_ref,
        recover=_recover,
        recovery_steps=("recover",),
    ),
)
