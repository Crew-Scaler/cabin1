"""State files, previous copies, format versions, audit log, limits (unit C1).

Every state file is JSON with "format". Write a temporary file in the same
folder, flush it, rename it over the old one, and keep one previous copy.

A damaged file is renamed to ``NAME.damaged-ID`` and never deleted. While such a
file is there and nothing readable is left, the record is an error and not
unknown. Changes to the files of a folder hold a lock on that folder.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, cast

from cabin1 import contract

Check = Callable[[Mapping[str, Any]], bool]

_DAMAGED = ".damaged-"
_KEPT = ".kept-"  # a damaged copy of a record that was deleted later
# Limits where a higher value is the tighter one.
_HIGHER_IS_TIGHTER = frozenset({"min_free_disk_gib"})
# Smallest value the owner may set; 1 where not listed. For most limits 0 would
# switch the limit off, for example "timeout 0" or "sbx create --cpus 0".
_MINIMUM = {
    "max_running": 2,  # install and submit need two sandboxes (design 11)
    "lock_wait_s": 0,
    "job_wait_max_s": 0,
    "sbx_retry_wait_s": 0,
    "job_inner_grace_s": 0,
    "min_free_disk_gib": 0,
}
_OPTIONAL_TEXT = (str, type(None))
_PROJECT_FIELDS: dict[str, tuple[type, ...]] = {
    "project": (str,),
    "sandbox": (str,),
    "sandbox_id": _OPTIONAL_TEXT,
    "created_at": (str,),
    "image_digest": (str,),
    "cpus": (int,),
    "memory_gib": (int,),
    "disk_gib": (int,),
    "stuck": _OPTIONAL_TEXT,
    "seed": (dict, type(None)),
    "last_install": _OPTIONAL_TEXT,
    "last_submit": _OPTIONAL_TEXT,
}
_AUDIT_FIELDS: dict[str, tuple[type, ...]] = {
    "ts": (str,),
    "command": (str,),
    "project": _OPTIONAL_TEXT,
    "exit_code": (int,),
    "changed": (str,),
    "detail": (dict,),
}


class Damaged(contract.CabinError):
    """A state file of which no copy may or can be used."""


def _damaged(message: str, changed: contract.Changed | None = None) -> Damaged:
    return Damaged(
        contract.Exit.PREREQUISITE,
        f"{message} Damaged files are kept beside it as *{_DAMAGED}*.",
        next=contract.ASK_OWNER,
        changed=changed,
    )


def _bad_config(problem: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.PREREQUISITE,
        f"In {contract.paths().config}, {problem}.",
        next=contract.ASK_OWNER,
    )


def _fits(value: Mapping[str, Any], fields: Mapping[str, tuple[type, ...]]) -> bool:
    """Check that every field is there with one of its types, and none is a bool."""
    return all(
        name in value
        and isinstance(value[name], types)
        and not isinstance(value[name], bool)
        for name, types in fields.items()
    )


def _parse(data: bytes, path: Path) -> dict[str, Any] | None:
    """Return the object of a file or line, or None if it is not one.

    Raises for an object of a newer format.
    """
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    found = value.get("format") if isinstance(value, dict) else None
    if not isinstance(found, int) or isinstance(found, bool):
        return None
    if found > contract.FORMAT:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"{path} was written by a newer cabin1; update cabin1.",
            next=contract.ASK_OWNER,
        )
    return value if found == contract.FORMAT else None


def _load(path: Path, check: Check | None = None) -> tuple[bool, dict[str, Any] | None]:
    """Tell whether a file exists, and return its record if it is readable."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return False, None
    record = _parse(data, path)
    if record is not None and check is not None and not check(record):
        record = None
    return True, record


def _previous(path: Path) -> Path:
    return path.with_name(path.name + ".prev")


def _damaged_copies(path: Path) -> list[Path]:
    """Return the renamed damaged files of a record and of its previous copy."""
    prefixes = (path.name + _DAMAGED, _previous(path).name + _DAMAGED)
    try:
        items = list(path.parent.iterdir())
    except FileNotFoundError:
        return []
    return [item for item in items if item.name.startswith(prefixes)]


def _set_aside(path: Path) -> Path:
    """Rename a damaged file; it is never deleted."""
    target = path.with_name(path.name + _DAMAGED + contract.new_id())
    os.rename(path, target)
    _sync(path.parent)
    return target


def _sync(folder: Path) -> None:
    """Flush the entries of a folder to disk."""
    handle = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


@contextlib.contextmanager
def _locked(folder: Path) -> Iterator[None]:
    """Keep other processes from changing the state files of a folder."""
    handle = os.open(folder, os.O_RDONLY)  # not inherited by child processes
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _make_folders(folder: Path) -> None:
    """Create a folder and its missing parents, all for the owner only."""
    missing = []
    while not folder.is_dir():
        missing.append(folder)
        folder = folder.parent
    for item in reversed(missing):
        item.mkdir(mode=0o700, exist_ok=True)
        _sync(item.parent)


def _replace(path: Path, data: bytes) -> None:
    """Write a temporary file, flush it and rename it over ``path``."""
    handle, name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "wb") as draft:
            draft.write(data)
            draft.flush()
            os.fsync(draft.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    _sync(path.parent)


def _owners_only(path: Path) -> bool:
    """Tell whether a file is one that is never guessed (design 11)."""
    paths = contract.paths()
    folders = (paths.approvals, paths.github_apps)
    return path in (paths.config, paths.repos) or any(
        folder in path.parents for folder in folders
    )


def _recover(
    path: Path, warnings: list[str], check: Check | None
) -> dict[str, Any] | None:
    """Deal with a file that is missing or damaged; the folder is locked."""
    exists, record = _load(path, check)
    if record is not None:  # another process was faster
        return record
    previous = _previous(path)
    has_previous, former = _load(previous, check)
    guarded = _owners_only(path)
    changed = None
    if exists:
        aside = _set_aside(path)
        changed = contract.Changed.YES
        warnings.append(
            f"State file {path} was damaged; it was renamed to {aside.name}."
        )
    if former is not None and not guarded:
        _replace(path, previous.read_bytes())
        warnings.append(f"State file {path} was restored from its previous copy.")
        return former
    if has_previous and former is None:
        aside = _set_aside(previous)
        changed = contract.Changed.YES
        warnings.append(
            f"The previous copy of {path} was damaged; it was renamed to {aside.name}."
        )
    if former is not None:
        raise _damaged(
            f"State file {path} is missing or damaged and is never guessed; the "
            f"owner has to restore it, the previous copy is {previous.name}.",
            changed,
        )
    if changed is None and not _damaged_copies(path):
        return None
    raise _damaged(
        f"State file {path} is damaged and no copy is readable; the owner has to "
        "restore it.",
        changed,
    )


def _keep_damaged(path: Path, marker: str = _DAMAGED) -> None:
    """Set a file aside if it is not readable, and report it in the audit log.

    For writes and deletes, which have no list of warnings. The report comes
    first, so that no file is renamed without one. It names the file as renamed
    then; a later delete changes ``.damaged-`` to ``.kept-`` and keeps the ID.
    """
    exists, record = _load(path)  # raises for a newer file
    if not exists or record is not None:
        return
    target = path.with_name(path.name + marker + contract.new_id())
    paths = contract.paths()
    project = None
    if paths.projects in path.parents:
        project = path.relative_to(paths.projects).parts[0]
    name = path.relative_to(paths.root) if paths.root in path.parents else path
    audit(
        "state",
        project,
        contract.Exit.OK,
        contract.Changed.YES,
        {"file": name.as_posix(), "renamed_to": target.name},
    )
    os.rename(path, target)
    _sync(path.parent)


def _read(
    path: Path, warnings: list[str], check: Check | None = None
) -> dict[str, Any] | None:
    record = _load(path, check)[1]
    if record is not None:
        return record
    if not path.parent.is_dir():
        return None
    with _locked(path.parent):
        return _recover(path, warnings, check)


def read_record(path: Path, warnings: list[str]) -> dict[str, Any] | None:
    """Return a state file, or None if it never existed.

    A damaged file is renamed and reported in ``warnings``, and the previous
    copy is returned. Raises ``CabinError`` if no copy is readable, and for a
    file of a newer format (exit code 3), which is left unchanged.

    Configuration, the repository registry and approvals are never taken from
    the previous copy: ``Damaged`` is raised until the owner restores them.
    """
    return _read(path, warnings)


def write_record(path: Path, record: Mapping[str, Any]) -> None:
    """Replace a state file safely. Creates folders for the owner only."""
    if record.get("format") != contract.FORMAT:
        raise ValueError(f"a state record needs format {contract.FORMAT}")
    data = (json.dumps(dict(record), allow_nan=False) + "\n").encode("utf-8")
    _make_folders(path.parent)
    with _locked(path.parent):
        previous = _previous(path)
        old = _load(path)[1]
        _keep_damaged(previous)
        if old is not None:
            _replace(previous, path.read_bytes())
        else:
            _keep_damaged(path)
        _replace(path, data)


def delete_record(path: Path) -> None:
    """Remove a state file and its previous copy. A missing file is fine."""
    if not path.parent.is_dir():
        return
    with _locked(path.parent):
        previous = _previous(path)
        for file in (path, previous):
            _load(file)  # a newer file stops the delete before any change
        # The record itself goes last, so that an interrupted delete keeps it.
        for copy in _damaged_copies(path):
            os.rename(copy, copy.with_name(copy.name.replace(_DAMAGED, _KEPT)))
        for file in (previous, path):
            _keep_damaged(file, _KEPT)  # not damaged for a forgotten record
        previous.unlink(missing_ok=True)
        path.unlink(missing_ok=True)
        _sync(path.parent)


def load_limits() -> contract.Limits:
    """Return the shipped limits, tightened by the owner configuration.

    A looser value has no effect. An unknown name, a value that is not a whole
    number of at least the minimum, or a ``keep_awake`` that is not true or
    false is refused (exit code 3).
    """
    shipped = contract.Limits.from_json(
        json.loads((contract.share_dir() / "limits.json").read_text("utf-8"))
    )
    config = read_record(contract.paths().config, [])
    if config is None:
        return shipped
    if not isinstance(config.get("keep_awake", True), bool):
        raise _bad_config("keep_awake is not true or false")
    wanted = config.get("limits", {})
    values = dataclasses.asdict(shipped)
    if not isinstance(wanted, dict):
        raise _bad_config("limits is not an object")
    for name, value in wanted.items():
        minimum = _MINIMUM.get(name, 1)
        whole = isinstance(value, int) and not isinstance(value, bool)
        if name not in values or not whole or value < minimum:
            raise _bad_config(
                f"the limit {name!r} is unknown or not a whole number of at least "
                f"{minimum}"
            )
        tighter = max if name in _HIGHER_IS_TIGHTER else min
        values[name] = tighter(values[name], value)
    return contract.Limits(**values)


def keep_awake(warnings: list[str]) -> bool:
    """Tell whether the owner lets a worker keep the host awake (D-14).

    Only a readable ``"keep_awake": false`` turns it off. A configuration that
    cannot be used leaves it on and is reported in ``warnings``; nothing is
    raised for it, so that a job is not held up by this setting.
    """
    path = contract.paths().config
    try:
        config = read_record(path, warnings)
    except contract.CabinError as error:
        problem = error.message
    except OSError as error:
        problem = f"{path} cannot be read: {error.strerror}."
    else:
        value = True if config is None else config.get("keep_awake", True)
        if isinstance(value, bool):
            return value
        problem = f"In {path}, keep_awake is not true or false."
    warnings.append(f"The host is kept awake, as by default. {problem}")
    return True


def _is_project(project: str) -> Check:
    """Return the check of the record of one project."""

    def check(record: Mapping[str, Any]) -> bool:
        if not _fits(record, _PROJECT_FIELDS):
            return False
        seed = record["seed"]
        return (
            record["project"] == project
            and record["sandbox"] == contract.sandbox_name(project)
            and (
                seed is None
                or _fits(seed, {"repo": (str,), "ref": (str,), "commit": (str,)})
            )
        )

    return check


def load_project(project: str, warnings: list[str]) -> contract.ProjectRecord | None:
    """Return the record of a project, or None for an unknown project."""
    path = contract.paths().project_record(project)
    record = _read(path, warnings, _is_project(project))
    return cast("contract.ProjectRecord | None", record)


def save_project(record: contract.ProjectRecord) -> None:
    """Write the record of a project."""
    path = contract.paths().project_record(record["project"])
    if not _is_project(record["project"])(record):
        raise ValueError("incomplete or invalid project record")
    write_record(path, record)


def delete_project(project: str) -> None:
    """Forget a project that was removed."""
    delete_record(contract.paths().project_record(project))


def list_projects() -> list[str]:
    """Return the names of the recorded projects, sorted.

    A project whose record is damaged is listed too.
    """
    paths = contract.paths()
    try:
        folders = list(paths.projects.iterdir())
    except FileNotFoundError:
        return []
    found = []
    for folder in folders:
        if not contract.valid_project(folder.name):
            continue
        path = paths.project_record(folder.name)
        if path.exists() or _previous(path).exists() or _damaged_copies(path):
            found.append(folder.name)
    return sorted(found)


def _owner_opener(name: str, flags: int) -> int:
    return os.open(name, flags, 0o600)


def audit(
    command: str,
    project: str | None,
    exit_code: int,
    changed: contract.Changed,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Append one line. Each command that changes something calls this."""
    entry: contract.AuditEntry = {
        "format": contract.FORMAT,
        "ts": contract.timestamp(),
        "command": command,
        "project": project,
        "exit_code": int(exit_code),
        "changed": changed.value,
        "detail": dict(detail or {}),
    }
    line = (json.dumps(entry, allow_nan=False) + "\n").encode("utf-8")
    log = contract.paths().audit_log
    _make_folders(log.parent)
    with open(log, "a+b", opener=_owner_opener) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        old = handle.read()
        if old:
            _parse(old.rstrip(b"\n").rsplit(b"\n", 1)[-1], log)  # refuses newer
            if not old.endswith(b"\n"):
                line = b"\n" + line  # keep the new entry apart from a cut-off one
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def read_audit(project: str | None, warnings: list[str]) -> list[contract.AuditEntry]:
    """Return the entries, oldest first. A cut-off last line is reported."""
    log = contract.paths().audit_log
    try:
        with open(log, "rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)  # no line is half written
            data = handle.read()
    except FileNotFoundError:
        return []
    entries = []
    for number, line in enumerate(data.split(b"\n"), 1):
        if not line:
            continue
        entry = _parse(line, log)
        if entry is None or not _fits(entry, _AUDIT_FIELDS):
            warnings.append(
                f"Line {number} of the audit log is cut off or damaged; skipped."
            )
        elif project is None or entry["project"] == project:
            entries.append(cast("contract.AuditEntry", entry))
    return entries
