"""Project locks and places for running sandboxes (unit C2).

Locks use ``flock``, so they cannot go stale. A lock descriptor is never passed
on to a child process. No command turns a shared lock into an exclusive one.

Who holds a project or a place is written to a small file of its own, which the
holder keeps locked. A file that nobody locks was left by a killed process.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import fcntl
import json
import os
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from cabin1 import contract

_POLL_S = 0.02
# Longer for places: each look asks sbx which sandboxes run.
_PLACE_POLL_S = 1.0
# Tries after the time is up while a lock is taken and nobody says by whom:
# a holder writes its file right after it takes the lock.
_UNNAMED_TRIES = 25


def _make_dirs(folder: Path) -> None:
    """Create a folder and its missing parents for the owner only."""
    if not folder.is_dir():
        _make_dirs(folder.parent)
        folder.mkdir(mode=0o700, exist_ok=True)


def _is_file_at(number: int, path: Path) -> bool:
    try:
        found = os.stat(path)
    except FileNotFoundError:
        return False
    return os.path.samestat(found, os.fstat(number))


def _try_lock(path: Path, mode: int) -> int | None:
    """Return a descriptor that holds the lock of the file, or None."""
    while True:
        _make_dirs(path.parent)
        number = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(number, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(number)
            return None
        if _is_file_at(number, path):
            return number
        # Removed or replaced meanwhile: the lock is that of the file at path.
        os.close(number)


def _take_all(wanted: Sequence[tuple[Path, int]]) -> list[int] | None:
    """Take every lock or none."""
    held: list[int] = []
    for path, mode in wanted:
        number = _try_lock(path, mode)
        if number is None:
            for other in held:
                os.close(other)
            return None
        held.append(number)
    return held


def _someone_has(number: int) -> bool:
    """Tell whether the file is locked alone. Looking does not disturb others."""
    try:
        fcntl.flock(number, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    return False


@contextlib.contextmanager
def _announced(folder: Path, content: Mapping[str, Any]) -> Iterator[None]:
    """Keep a locked file that says who holds something."""
    name = contract.new_id()
    draft, final = folder / f".{name}.lock", folder / f"{name}.lock"
    number = _try_lock(draft, fcntl.LOCK_EX)
    if number is None:
        raise RuntimeError(f"a new file is locked already: {draft.name}")
    try:
        draft.write_text(json.dumps(content), "utf-8")
        os.replace(draft, final)  # appears complete and locked
        yield
    finally:
        final.unlink(missing_ok=True)
        os.close(number)


def _announcements(folder: Path) -> list[dict[str, Any]]:
    """Read the files of living holders and remove those of dead ones."""
    found: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.lock")):
        if path.name.startswith("."):
            continue  # not yet complete
        try:
            with open(path, encoding="utf-8") as handle:
                if _someone_has(handle.fileno()):
                    found.append(json.load(handle))
                else:
                    path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue  # released just now
    return found


def _holder_folder(project: str) -> Path:
    return contract.paths().project(project) / "holders"


def _active(entry: Mapping[str, Any]) -> contract.Active:
    return {
        "id": entry["id"],
        "command": entry["command"],
        "deadline": entry["deadline"],
    }


def _blocker(project: str, wanted: contract.Lock) -> contract.Active | None:
    """Return who keeps ``wanted`` waiting, the job first."""
    found = [
        entry
        for entry in _announcements(_holder_folder(project))
        if not contract.can_run_together(contract.Lock(entry["mode"]), wanted)
    ]
    found.sort(key=lambda entry: entry["mode"] != contract.Lock.JOB.value)
    return _active(found[0]) if found else None


def _next_step(project: str | None, active: contract.Active | None) -> str:
    if project is None:
        return "cabin1 status --json"
    if active and contract.valid_id(active["id"]):
        if contract.paths().job(project, active["id"]).exists():
            return (
                f"cabin1 job --project {project} --id {active['id']} --wait 90 --json"
            )
    return f"cabin1 status --project {project} --json"


def _busy(
    message: str, project: str | None, active: contract.Active | None
) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.CONFLICT,
        message,
        next=_next_step(project, active),
        retryable=True,
        active=active,
    )


def _lock_files(project: str, mode: contract.Lock) -> list[tuple[Path, int]]:
    layout = contract.paths()
    lock = layout.project_lock(project)
    if mode is contract.Lock.SHARED:
        return [(lock, fcntl.LOCK_SH)]
    if mode is contract.Lock.JOB:
        return [(layout.job_lock(project), fcntl.LOCK_EX), (lock, fcntl.LOCK_SH)]
    if mode is contract.Lock.EXCLUSIVE:
        return [(lock, fcntl.LOCK_EX)]
    raise ValueError(f"{mode} does not hold a project")


@contextlib.contextmanager
def project_lock(
    project: str, mode: contract.Lock, wait_s: float, holder: contract.Active
) -> Iterator[None]:
    """Hold the project lock, shared, as the one job, or alone.

    ``holder`` is what others see as ``active``. After ``wait_s`` seconds raises
    ``CabinError`` with exit code 5 and ``active``.
    """
    wanted = _lock_files(project, mode)
    end = contract.Deadline.after(wait_s)
    active: contract.Active | None = None
    unnamed = 0
    while (held := _take_all(wanted)) is None:
        active = _blocker(project, mode) or active
        if end.expired():
            unnamed += 1
            if active or unnamed > _UNNAMED_TRIES:
                raise _busy(f"Project {project} is busy.", project, active)
        contract.clock().sleep(_POLL_S)
    try:
        with _announced(_holder_folder(project), {**holder, "mode": mode.value}):
            yield
    finally:
        for number in held:
            os.close(number)


def holders(project: str) -> list[contract.Active]:
    """Return what is using the project now. Never waits."""
    return [_active(entry) for entry in _announcements(_holder_folder(project))]


@contextlib.contextmanager
def file_lock(path: Path, wait_s: float = 0.0) -> Iterator[bool]:
    """Lock a file alone; the value is False if it stayed locked elsewhere.

    For operation records, markers and host-wide locks in ``paths().locks``.
    """
    end = contract.Deadline.after(wait_s)
    number = _try_lock(path, fcntl.LOCK_EX)
    while number is None and not end.expired():
        contract.clock().sleep(_POLL_S)
        number = _try_lock(path, fcntl.LOCK_EX)
    try:
        yield number is not None
    finally:
        if number is not None:
            os.close(number)


def is_locked(path: Path) -> bool:
    """Tell whether another process holds the lock of an existing file."""
    try:
        with open(path, "rb") as handle:
            return _someone_has(handle.fileno())
    except FileNotFoundError:
        return False


def _no_place(limit: int, taken: Collection[str]) -> contract.CabinError:
    """Exit code 5, with the work that uses a place, if there is any."""
    message = f"No place for another running sandbox; the limit is {limit}."
    for name in sorted(taken):
        project = contract.project_of(name)
        if project is None:
            continue
        active = _blocker(project, contract.Lock.EXCLUSIVE)
        if active:
            return _busy(message, project, active)
    return _busy(message, None, None)


@contextlib.contextmanager
def places(
    names: Sequence[str],
    limit: int,
    running: Callable[[], Collection[str]],
    wait_s: float,
) -> Iterator[None]:
    """Reserve a place for each of these sandboxes, all or none.

    ``running`` returns the names of running sandboxes, stuck ones included; a
    name that runs already needs no new place. Raises exit code 5 after
    ``wait_s`` seconds.
    """
    wanted = set(names)
    if len(wanted) > limit:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"This needs {len(wanted)} running sandboxes, but the limit is {limit}.",
            next=contract.ASK_OWNER,
        )
    folder = contract.paths().places
    guard = contract.paths().locks / "places.lock"
    end = contract.Deadline.after(wait_s)
    taken: set[str] = set()
    with contextlib.ExitStack() as mine:
        while True:
            with file_lock(guard, max(end.remaining(), 1.0)) as guarded:
                if guarded:
                    # Reservations first: one that ends after this look belongs
                    # to a sandbox that ``running`` then already names.
                    reserved = {
                        name
                        for entry in _announcements(folder)
                        for name in entry["names"]
                    }
                    taken = reserved | set(running())
                    new = wanted - taken
                    if not new or len(taken) + len(new) <= limit:
                        entry = {"names": sorted(wanted)}
                        mine.enter_context(_announced(folder, entry))
                        break
            if end.expired():
                raise _no_place(limit, taken)
            contract.clock().sleep(min(_PLACE_POLL_S, end.remaining()))
        yield
