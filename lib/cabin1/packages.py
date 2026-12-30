"""Replacing packages as one set, and the offline build (unit D6, design 8, 11).

The interfaces that ``install`` (unit D5) calls. Paths are relative to the
project folder, which is the working directory of ``sbx exec``. The caller holds
the project exclusively.

The set is replaced by scripts that run inside the project sandbox. The old
packages are moved into the stage, under ``.cabin1-old``, so that each script can
tell from the folders alone how far the work went, and can be stopped anywhere
and run again. Nothing in a stage is deleted before the whole stage was renamed
away: an entry that is missing from a stage was moved out of it. Undoing and
discarding need no new file or folder, so a full disk does not block them.

Everything a script says is untrusted and checked here.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from cabin1 import contract, execute, operations, paths, sbx, state

# The points at which ``replace`` and ``recover`` can be interrupted. The command
# that calls them declares them in its ``steps`` and ``recovery_steps``.
STEPS = ("set-recorded", "set-swapped", "set-final")
RECOVERY_STEPS = ("set-restore", "set-discard")

_STAGE = "../.cabin1-install-"
_STAGE_NAME = re.compile(r"\.\./\.cabin1-install-[A-Za-z0-9-]{1,64}")
_KEY = "replace"  # in ``data`` of the operation record
# The design command, which builds and installs the project's own packages.
_BUILD = ("uv", "sync", "--locked", "--offline", "--no-build-isolation")
# What Python says when a build backend is not installed.
_NO_MODULE = re.compile(r"No module named ['\"]([A-Za-z0-9_]+)")
# Modules whose package has another name than the module with hyphens.
_DISTRIBUTIONS = {
    "mesonpy": "meson-python",
    "pdm": "pdm-backend",
    "poetry": "poetry-core",
}
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")

# Arguments of the scripts: one JSON object. They run isolated (-I), so that no
# file of the project is imported as a module.

# Says what of the old packages is there, and refuses a set that cannot be moved.
_PLAN = """
import glob, json, os, sys

spec = json.loads(sys.argv[1])
stage, folders, files = spec["stage"], spec["folders"], spec["files"]
locks = ["package-lock.json", "npm-shrinkwrap.json"]
staged_locks = [os.path.join(stage, name) for name in locks]
unread = []


def linked(path):
    # Tell whether a parent of the path is a link or not a folder.
    parts = path.split("/")[:-1]
    for end in range(1, len(parts) + 1):
        parent = "/".join(parts[:end])
        if os.path.islink(parent):
            return True
        if os.path.lexists(parent) and not os.path.isdir(parent):
            return True
    return False


def read(path):
    if not os.path.lexists(path):
        return {}
    try:
        with open(path, "rb") as handle:
            found = json.load(handle)
    except (OSError, ValueError, RecursionError):
        found = None
    if isinstance(found, dict):
        return found
    unread.append(path)
    return {}


for names, is_there in ((folders, os.path.isdir), (files, os.path.isfile)):
    for name in names:
        source = os.path.join(stage, name)
        if linked(source) or os.path.islink(source) or not is_there(source):
            sys.exit("The staged " + name + " is missing or is something else.")
        if linked(name):
            sys.exit(name + " lies behind a symbolic link.")

old = []
python = ".venv" in folders or any(
    os.path.lexists(path) for path in ("uv.lock", os.path.join(stage, "uv.lock"))
)
if python and os.path.lexists(".venv"):
    old.append(".venv")
node = any(name.split("/")[-1] == "node_modules" for name in folders)
if node or any(os.path.lexists(path) for path in locks + staged_locks):
    # The top level and every workspace package, as far as anything names them.
    members = {""}
    for path in locks + staged_locks + ["node_modules/.package-lock.json"]:
        packages = read(path).get("packages")
        for key in packages if isinstance(packages, dict) else ():
            parts = key.split("/")
            if "node_modules" in parts:
                parts = parts[: parts.index("node_modules")]
            members.add("/".join(parts))
    workspaces = read("package.json").get("workspaces")
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    for pattern in workspaces if isinstance(workspaces, list) else ():
        if not isinstance(pattern, str) or pattern.startswith(("!", "/")):
            continue
        if ".." not in pattern.split("/"):  # never search outside the project
            found = glob.glob(pattern.removeprefix("./"), recursive=True)
            members.update(name.rstrip("/") for name in found)
    for member in sorted(members):
        parts = member.split("/") if member else []
        if {"", ".", "..", "node_modules", ".venv"} & set(parts):
            continue
        path = "/".join(parts + ["node_modules"])
        if os.path.lexists(path) and not linked(path):
            old.append(path)
for name in folders + files:
    if os.path.lexists(name) and name not in old:
        old.append(name)
print(json.dumps({"old": old, "unread": unread}))
"""

# Moves every old entry aside and every new one into place, and flushes the disk.
_SWAP = """
import json, os, sys

spec = json.loads(sys.argv[1])
stage = spec["stage"]
for name in spec["old"]:
    kept = os.path.join(stage, ".cabin1-old", name)
    os.makedirs(os.path.dirname(kept), exist_ok=True)
    os.rename(name, kept)
for name in spec["new"]:
    if os.path.lexists(name):
        sys.exit(name + " appeared while the packages were replaced.")
    os.makedirs(os.path.dirname(name) or ".", exist_ok=True)
    os.rename(os.path.join(stage, name), name)
os.sync()
"""

# Puts the old set back. An old entry is away exactly while it is in
# ``.cabin1-old``; an entry without a predecessor is new exactly while it is not
# in the stage.
_RESTORE = """
import json, os, sys, tempfile

spec = json.loads(sys.argv[1])
stage, old, new = spec["stage"], spec["old"], spec["new"]
if not os.path.isdir(stage):
    sys.exit(0)  # never made, or restored and discarded before
for name in new:
    staged = os.path.join(stage, name)
    if name not in old and not os.path.lexists(staged) and os.path.lexists(name):
        os.makedirs(os.path.dirname(staged), exist_ok=True)
        os.rename(name, staged)
for name in old:
    kept = os.path.join(stage, ".cabin1-old", name)
    if os.path.lexists(kept):
        if os.path.lexists(name):
            # Back to where it was staged, which needs no new folder.
            aside = os.path.join(stage, name)
            if name not in new or os.path.lexists(aside):
                made = tempfile.mkdtemp(prefix=".cabin1-new-", dir=stage)
                aside = os.path.join(made, "entry")
            os.rename(name, aside)
        os.makedirs(os.path.dirname(name) or ".", exist_ok=True)
        os.rename(kept, name)
os.sync()
"""

# Renames the stage away in one step, then deletes it.
_DISCARD = """
import json, os, shutil, sys

stage = json.loads(sys.argv[1])["stage"]
gone = stage + ".gone"
if os.path.lexists(stage):
    os.rename(stage, gone)
removed = os.path.lexists(gone)
if removed:
    for folder, _, _ in os.walk(gone):  # some packages have read-only folders
        try:
            os.chmod(folder, os.stat(folder).st_mode | 0o700)
        except OSError:
            pass  # what stays is reported below
    shutil.rmtree(gone, ignore_errors=True)
print(json.dumps({"removed": removed, "left": os.path.lexists(gone)}))
"""

# Names the build tools of the local packages that the lockfile does not have.
_TOOLS = """
import json, os, re, tomllib


def normal(name):
    return re.sub(r"[-_.]+", "-", name).lower()


with open("uv.lock", "rb") as handle:
    packages = tomllib.load(handle).get("package", [])
have = {normal(package["name"]) for package in packages}
needed = set()
for package in packages:
    source = package.get("source", {})
    folder = source.get("editable") or source.get("directory")
    if folder:
        with open(os.path.join(folder, "pyproject.toml"), "rb") as handle:
            build = tomllib.load(handle).get("build-system", {})
        for requirement in build.get("requires", ["setuptools"]):
            found = re.match(r"\\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
            if found:
                needed.add(normal(found[1]))
# uv builds with its own uv_build without installing it.
print(json.dumps(sorted(needed - have - {"uv-build"})))
"""


def _step(
    ctx: contract.Context, name: str, operation: operations.Operation | None = None
) -> None:
    """Mark a step, if the command that runs has it."""
    if name in ctx.command.steps + ctx.command.recovery_steps:
        if operation is None:
            ctx.step(name)
        else:
            operation.step(name)


def _is_package_folder(parts: Sequence[str]) -> bool:
    return list(parts) == [".venv"] or parts[-1] == "node_modules"


def _is_entry(name: object, folder: bool | None) -> bool:
    """Tell whether a name can be part of the set.

    ``folder`` says whether it has to be a package folder, a file, or either.
    Neither may lie inside another package folder.
    """
    if not isinstance(name, str):
        return False
    try:
        path = paths.safe_relative(name)
    except contract.CabinError:
        return False
    if path.as_posix() != name or not path.parts:
        return False
    if {"node_modules", ".venv"} & set(path.parts[:-1]):
        return False
    return folder is None or _is_package_folder(path.parts) is folder


def _all_entries(names: object, folder: bool | None = None) -> bool:
    return isinstance(names, list) and all(_is_entry(n, folder) for n in names)


def _untrusted(what: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.REFUSED,
        f"{what} is not acceptable, so the packages were not replaced.",
        next=contract.ASK_OWNER,
    )


def _script(
    ctx: contract.Context,
    project: str,
    script: str,
    spec: dict[str, Any],
    again: str | None = None,
) -> bytes:
    """Run one script in the project sandbox and return what it printed.

    ``again`` is the next step after a failure; by default it looks into the
    project, which first settles what the failure left.
    """
    done = execute.run_inside(
        ctx,
        contract.sandbox_name(project),
        ["python3", "-I", "-c", script, json.dumps(spec)],
        state.load_limits().job_timeout_s,
    )
    again = again or execute.look(project)
    execute.require_success(done, again, again)
    if done.truncated:
        raise _untrusted("The answer of the sandbox, which is too long,")
    return done.stdout


def _answer(output: bytes) -> dict[str, Any]:
    try:
        found = json.loads(output)
    except (ValueError, RecursionError):
        found = None
    if not isinstance(found, dict):
        raise _untrusted("The answer of the sandbox")
    return found


def _discard(
    ctx: contract.Context, project: str, stage: str, again: str | None = None
) -> bool:
    """Delete a stage; True if there was one."""
    found = _answer(_script(ctx, project, _DISCARD, {"stage": stage}, again))
    if found.get("left"):
        ctx.warn(
            f"Some old package files could not be deleted; they are in {stage}.gone "
            "beside the project folder in the sandbox."
        )
    return bool(found.get("removed"))


# pylint: disable-next=too-many-arguments,too-many-positional-arguments  # one set
def replace(
    ctx: contract.Context,
    operation: operations.Operation,
    project: str,
    stage: str,
    folders: Sequence[str],
    files: Sequence[str],
) -> None:
    """Put the staged packages in place as one set.

    ``stage`` is a folder in the project sandbox, outside the project folder and
    on the same file system (``../.cabin1-install-ID``). It holds the new
    ``folders`` (``.venv`` and each ``node_modules``) and ``files`` (a changed
    lockfile) at the paths they are to have. Old package folders that have no
    successor are removed too. ``operation`` is the record of the caller.
    """
    if not _STAGE_NAME.fullmatch(stage):
        raise ValueError(f"not a staging folder: {stage!r}")
    new_folders, new_files = list(folders), list(files)
    if not (_all_entries(new_folders, True) and _all_entries(new_files, False)):
        raise _untrusted("A name of a staged package folder or file")
    spec = {"stage": stage, "folders": new_folders, "files": new_files}
    plan = _answer(_script(ctx, project, _PLAN, spec))
    old, unread = plan.get("old"), plan.get("unread")
    new = new_folders + new_files
    # An old entry is a package folder, or has a successor of the same name.
    if not isinstance(old, list) or not all(
        _is_entry(name, None if name in new else True) for name in old
    ):
        raise _untrusted("The sandbox's list of old packages")
    if not isinstance(unread, list):
        raise _untrusted("The answer of the sandbox")
    if unread:
        ctx.warn(
            "These could not be read to find old package folders: "
            f"{', '.join(map(str, unread))}."
        )
    swap: dict[str, Any] = {"stage": stage, "old": old, "new": new}
    operation.note(**{_KEY: {**swap, "final": False}})
    _step(ctx, "set-recorded", operation)
    _script(ctx, project, _SWAP, swap)
    _step(ctx, "set-swapped", operation)
    # The script has flushed the disk, so the new set may now be recorded.
    operation.note(**{_KEY: {**swap, "final": True}})
    ctx.did_change()
    _step(ctx, "set-final", operation)
    _discard(ctx, project, stage)


def _is_set(found: object) -> bool:
    """Tell whether this is a record of a set, with names that can be in one."""
    if not isinstance(found, dict) or not isinstance(found.get("final"), bool):
        return False
    stage, old, new = found.get("stage"), found.get("old"), found.get("new")
    if not isinstance(stage, str) or not _STAGE_NAME.fullmatch(stage):
        return False
    if not isinstance(old, list) or not isinstance(new, list):
        return False
    if not _all_entries(old) or not _all_entries(new):
        return False
    return all(_is_entry(name, True) or name in new for name in old)


def _recorded(record: contract.OperationRecord) -> dict[str, Any] | None:
    """Return what ``replace`` recorded, checked like any other input."""
    found: dict[str, Any] | None = record["data"].get(_KEY)
    if found is None or _is_set(found):
        return found
    raise contract.CabinError(
        contract.Exit.ERROR,
        f"Operation record {record['id']} of project {record['project']} is not valid.",
        next=contract.ASK_OWNER,
    )


def _same_sandbox(ctx: contract.Context, record: contract.OperationRecord) -> bool:
    """Tell whether the sandbox that the work ran in is still there."""
    name = contract.sandbox_name(record["project"])
    entry = operations.sandbox_entry(sbx.Sbx(state.load_limits()), name)
    if entry is None or operations.replaced_sandbox(ctx, name):
        return False
    if record["sandbox"] != name or record["sandbox_id"] is None:
        return True
    return entry.id == record["sandbox_id"]


def recover(ctx: contract.Context, record: contract.OperationRecord) -> list[str]:
    """Settle an interrupted ``replace`` and delete its stage.

    A set recorded as final is kept; otherwise the old one comes back, lockfile
    included. Returns what was done. The caller's ``recover`` calls this.

    Without a record of ``replace``, the stage ``../.cabin1-install-ID`` with the
    ID of the operation record is deleted.
    """
    project = record["project"]
    held = _recorded(record)
    stage = held["stage"] if held else _STAGE + record["id"]
    if not _STAGE_NAME.fullmatch(stage):
        raise ValueError(f"not a staging folder: {stage!r}")
    if not _same_sandbox(ctx, record):
        return [
            f"The sandbox of project {project} is not the one of the interrupted "
            "install, so its packages were not touched."
        ]
    done = []
    if held and not held["final"]:
        _step(ctx, "set-restore")
        swap = {key: held[key] for key in ("stage", "old", "new")}
        # Any command in the project would only run this recovery again.
        _script(ctx, project, _RESTORE, swap, contract.ASK_OWNER)
        ctx.did_change()
        done.append(
            f"The interrupted install of project {project} was undone; the previous "
            "packages are in place."
        )
    elif held:
        done.append(f"The new packages of project {project} were kept.")
    _step(ctx, "set-discard")
    if _discard(ctx, project, stage, contract.ASK_OWNER) and not done:
        done.append(f"The unfinished install files of project {project} were deleted.")
    return done


# --- The project's own packages -----------------------------------------------


def _locked_tools(ctx: contract.Context, project: str) -> list[str]:
    """Return the build tools that the lockfile lacks, if that can be told."""
    try:
        found = json.loads(_script(ctx, project, _TOOLS, {}))
    except (contract.CabinError, ValueError, RecursionError):
        return []  # the error of the build is reported all the same
    if not isinstance(found, list):
        return []
    return [n for n in found if isinstance(n, str) and _NAME.fullmatch(n)]


def _missing_tools(ctx: contract.Context, project: str, said: str) -> list[str]:
    """Name the build tools that the failed build did not have."""
    found = _locked_tools(ctx, project)
    if found:
        return found
    modules = _NO_MODULE.findall(said)
    return sorted({_DISTRIBUTIONS.get(m, m.replace("_", "-").lower()) for m in modules})


def _not_built(
    ctx: contract.Context,
    project: str,
    why: str,
    missing: Sequence[str] = (),
    output: dict[str, Any] | None = None,
) -> dict[str, Any]:
    again = f"`cabin1 install --project {project}"
    if missing:
        why = (
            f"the build tool {', '.join(missing)} is not installed; add it to a "
            f"development group and run {again} --update-lockfile`"
        )
    else:
        why = f"{why}; run {again}` to try again"
    message = f"Only the dependencies were installed, not the project itself: {why}."
    ctx.warn(message)
    return {
        "status": "failed",
        "missing_build_tools": list(missing),
        **(output or {"stdout": "", "stderr": "", "truncated": False}),
    }


def build_local(ctx: contract.Context, project: str, manager: str) -> dict[str, Any]:
    """Build and install the project's own packages offline.

    A failure is reported in the result and in a warning, not raised.

    ``status`` is ``installed``, ``failed`` or ``not_needed``. Only uv projects
    have something to build: npm links its workspaces itself, and a pip project
    is a list of requirements.
    """
    if manager != "uv":
        return {
            "status": "not_needed",
            "missing_build_tools": [],
            "stdout": "",
            "stderr": "",
            "truncated": False,
        }
    try:
        done = execute.run_inside(
            ctx,
            contract.sandbox_name(project),
            list(_BUILD),
            state.load_limits().job_timeout_s,
        )
    except contract.CabinError as error:
        return _not_built(ctx, project, error.message.rstrip("."))
    output = execute.output(done)
    if done.timed_out:
        return _not_built(ctx, project, "the build reached its time limit", (), output)
    if not done.exit_code:
        return {"status": "installed", "missing_build_tools": [], **output}
    missing = _missing_tools(ctx, project, output["stderr"])
    why = f"uv failed with exit code {done.exit_code}"
    return _not_built(ctx, project, why, missing, output)
