"""Path and link checks for copies, exports and candidates (unit C7).

``problems`` applies the rules of publishing (design 12, point 2) to the entries
of a tree or archive; ``link_problems`` leaves out those about ``.git`` and names
that differ only by case, for files that go into a sandbox. Both refuse names
that no host holds, and cost memory in proportion to the names. The limits of an
archive are not checked here; ``tree_size`` counts for them.

``staged_parts``, ``staging``, ``opened`` and ``reading`` confine the host side
of ``cp``. They work from open folders and follow no symbolic link, so a path
that is swapped for a link after a check leads nowhere.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import unicodedata
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from cabin1 import contract

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Links that are followed in one path before it counts as a loop, and the names
# of targets that are walked for one link; a target that a host takes has less.
_FOLLOWED = 40
_STEPS = 1024
# The most bytes of one name on macOS and Linux.
_NAME_BYTES = 255
_FOLDER = os.O_RDONLY | os.O_DIRECTORY


@dataclass(frozen=True)
class Entry:
    """One entry of a tree or archive."""

    path: str
    kind: str  # file, dir, symlink, hardlink or other
    target: str = ""  # of a link


@dataclass(frozen=True)
class Problem:
    """Why an entry is refused."""

    path: str
    reason: str


def refusal(message: str) -> contract.CabinError:
    """The error for an unsafe path or link (exit code 2)."""
    return contract.CabinError(contract.Exit.INVALID, message, next=contract.ASK_OWNER)


def safe_relative(text: str) -> PurePosixPath:
    """Return a relative path without ``..``, or raise exit code 2."""
    path = PurePosixPath(text)
    if not text or path.is_absolute() or ".." in path.parts or _CONTROL.search(text):
        raise refusal(f"Not a relative path inside the project: {text!r}.")
    return path


def _folded(part: str) -> str:
    """Return what names that differ only by case or normalization share."""
    folded = unicodedata.normalize("NFD", part).casefold()
    return unicodedata.normalize("NFC", folded)


def _parts(path: str) -> list[str]:
    return [part for part in path.split("/") if part not in ("", ".")]


def _unstorable(parts: list[str], target: str) -> str | None:
    """Say why the host cannot hold the names of an entry."""
    try:
        longest = max((len(part.encode("utf-8")) for part in parts), default=0)
        target.encode("utf-8")
    except UnicodeEncodeError:
        return "name that is not UTF-8"
    if longest > _NAME_BYTES:
        return f"name longer than {_NAME_BYTES} bytes"
    return "not a name" if "\0" in target else None


def _bad_name(entry: Entry, publishing: bool) -> str | None:
    """Say what is wrong with an entry taken by itself."""
    parts = _parts(entry.path)
    if entry.path.startswith("/"):
        return "absolute path"
    if not entry.path or "\0" in entry.path or (not parts and entry.kind != "dir"):
        return "not a name"
    if ".." in parts:
        return "path with .."
    if publishing and any(_folded(part) == ".git" for part in parts):
        return ".git path"
    kinds = {"file": None, "dir": None, "symlink": None, "hardlink": "hardlink"}
    wrong_kind = kinds.get(entry.kind, "not a file, folder or symbolic link")
    return wrong_kind or _unstorable(parts, entry.target)


# The two trees below have one node for each name of a path. A list or tuple for
# each prefix would cost memory with the square of the depth.


@dataclass(slots=True)
class _Seen:
    """A name that an earlier entry has."""

    spelled: str
    kind: str
    below: dict[str, _Seen] = field(default_factory=dict)


@dataclass(slots=True)
class _Link:
    """A name on the way to a link, or a link."""

    target: str | None = None  # of a link
    below: dict[str, _Link] = field(default_factory=dict)


def _clash(
    entry: Entry, top: dict[str, _Seen], key: Callable[[str], str]
) -> str | None:
    """Add an entry and its folders; say if it collides with an earlier one."""
    parts = _parts(entry.path)
    below = top
    for count, part in enumerate(parts, 1):
        last = count == len(parts)
        kind = entry.kind if last else "dir"
        name = key(part)
        earlier = below.get(name)
        if earlier is None:
            earlier = below[name] = _Seen(part, kind)
        elif earlier.spelled != part:
            return "differs only by case or Unicode normalization"
        elif earlier.kind != kind:
            return "listed twice" if last else "below a link or file"
        elif last and kind != "dir":
            return "listed twice"
        below = earlier.below
    return None


def _links(entries: Iterable[Entry], key: Callable[[str], str]) -> _Link:
    """Return the tree of the links, to follow targets in."""
    top = _Link()
    for entry in entries:
        if entry.kind == "symlink":
            node = top
            for part in _parts(entry.path):
                name = key(part)
                node.below.setdefault(name, _Link())
                node = node.below[name]
            node.target = entry.target
    return top


def _child(node: _Link | None, name: str) -> _Link | None:
    return None if node is None else node.below.get(name)


def _stays_inside(
    where: list[str], target: str, links: _Link, key: Callable[[str], str]
) -> bool:
    """Follow a target from a folder; False if it leaves the tree or loops."""
    here: list[_Link | None] = [links]  # None: no link is at or below the name
    for part in where:
        here.append(_child(here[-1], part))
    todo = deque(target.split("/"))
    followed = steps = 0
    while todo:
        part = todo.popleft()
        steps += 1
        if steps > _STEPS:
            return False
        if part in ("", "."):
            continue
        if part == "..":
            if len(here) == 1:
                return False
            here.pop()
            continue
        node = _child(here[-1], key(part))
        if node is None or node.target is None:
            here.append(node)
            continue
        followed += 1
        if followed > _FOLLOWED or node.target.startswith("/"):
            return False
        todo.extendleft(reversed(node.target.split("/")))
    return True


def _problems(entries: Iterable[Entry], publishing: bool) -> list[Problem]:
    key: Callable[[str], str] = _folded if publishing else str
    listed = list(entries)
    links = _links(listed, key)
    seen: dict[str, _Seen] = {}
    found = []
    for entry in listed:
        reason = _bad_name(entry, publishing) or _clash(entry, seen, key)
        if reason is None and entry.kind == "symlink":
            where = [key(part) for part in _parts(entry.path)[:-1]]
            target = entry.target
            if not target or target.startswith("/"):
                reason = "absolute or empty link"
            elif not _stays_inside(where, target, links, key):
                reason = "link that leaves the project"
        if reason:
            found.append(Problem(entry.path, reason))
    return found


def tree_size(names: Iterable[str], most: int) -> int:
    """Count the files, folders and links that names would create.

    Counting stops at one more than ``most``.
    """
    top: dict[str, Any] = {}
    count = 0
    for name in names:
        below = top
        for part in _parts(name):
            if part not in below:
                below[part] = {}
                count += 1
                if count > most:
                    return count
            below = below[part]
    return count


def problems(entries: Iterable[Entry]) -> list[Problem]:
    """Check ``.git`` paths, case collisions, ``..`` and links (design 12)."""
    return _problems(entries, publishing=True)


def link_problems(entries: Iterable[Entry]) -> list[Problem]:
    """Check names and links only, for files that go into a sandbox."""
    return _problems(entries, publishing=False)


def check_local(path: Path, root: Path | None = None) -> Path:
    """Check a host path, below ``root`` if given; refuse unsafe links.

    A symbolic link passes only below ``root``, if it is relative and stays
    there. A file with several names and a special file never pass. A path that
    does not exist passes.
    """
    full = path if root is None else root / path
    try:
        info: os.stat_result | None = full.lstat()
    except FileNotFoundError:
        info = None
    except OSError as error:
        raise refusal(f"{full} cannot be read: {error.strerror}.") from error
    base = None if root is None else Path(os.path.realpath(root))
    if base is not None and full != root:
        real = Path(os.path.realpath(full.parent)) / full.name
        if ".." in path.parts or not real.is_relative_to(base):
            raise refusal(f"{full} is not inside {root}.")
    if info is None or stat.S_ISDIR(info.st_mode):
        return full
    if stat.S_ISLNK(info.st_mode):
        if (
            base is None
            or os.path.isabs(os.readlink(full))
            or not Path(os.path.realpath(full)).is_relative_to(base)
        ):
            raise refusal(f"{full} is a symbolic link that cannot be copied.")
    elif not stat.S_ISREG(info.st_mode):
        raise refusal(f"{full} is not a file or folder.")
    elif info.st_nlink > 1:
        raise refusal(f"{full} is a hardlink: the file has more than one name.")
    return full


# --- The host side of cp ----------------------------------------------------


def off_limits(why: str, folder: Path) -> contract.CabinError:
    """The error for a host path that ``cp`` may not use (exit code 8).

    ``why`` has no final period; ``folder`` is the staging folder.
    """
    return contract.CabinError(
        contract.Exit.REFUSED,
        f"{why}; cp uses only what is in the staging folder {folder}.",
        next=contract.ASK_OWNER,
        data={"staging": str(folder)},
    )


def staged_parts(text: str, project: str) -> tuple[str, ...]:
    """Return the names that lead from the staging folder to a host path.

    A relative path starts at the folder; an absolute one has to start with it,
    spelled exactly, so another letter case is refused. Only names are looked at
    here: whether one of them is a link shows when it is opened.
    """
    folder = contract.paths().staging(project)
    refused = off_limits(f"Not copied: {text!r} is not a path in it", folder)
    path = PurePosixPath(text)
    if not text or _CONTROL.search(text) or ".." in path.parts:
        raise refused
    if not path.is_absolute():
        return path.parts
    # The home folder may be reached through a link; both names are right.
    real = contract.StatePaths(Path(os.path.realpath(contract.state_root())))
    for base in (folder, real.staging(project)):
        if path.is_relative_to(base):
            return path.relative_to(base).parts
    raise refused


def lstat(folder: int, name: str) -> os.stat_result | None:
    """Look at a name in an open folder, not following it; None if not there."""
    try:
        return os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _open_in(folder: int, name: str, flags: int) -> int:
    """Open a name in an open folder; OSError if it is a symbolic link."""
    try:
        return os.open(name, flags | os.O_NOFOLLOW, dir_fd=folder)
    except OSError as error:
        found = lstat(folder, name)
        if found is None or not stat.S_ISLNK(found.st_mode):
            raise
        raise OSError(errno.ELOOP, "a symbolic link is in the path", name) from error


@contextlib.contextmanager
def folder_at(path: Path) -> Iterator[int]:
    """Open a folder that the caller trusts; links to it are followed."""
    number = os.open(path, _FOLDER)
    try:
        yield number
    finally:
        os.close(number)


@contextlib.contextmanager
def opened(
    folder: int, parts: Sequence[str] = (), *, create: bool = False
) -> Iterator[int]:
    """Open the folder ``parts`` below an open folder, following no link.

    ``create`` makes the folders that are missing. Raises OSError.
    """
    here = os.dup(folder)
    try:
        for part in parts:
            if part == ".." or "/" in part:
                raise OSError(errno.EINVAL, "not a name", part)
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=here)
            onward = _open_in(here, part, _FOLDER)
            os.close(here)
            here = onward
        yield here
    finally:
        os.close(here)


@contextlib.contextmanager
def staging(project: str) -> Iterator[int]:
    """Open the host staging folder of a project, which must exist.

    The folder is created for the owner only if it is missing. Nothing below the
    state folder is reached through a link. Raises OSError.
    """
    root = contract.state_root()
    *above, last = contract.paths().staging(project).relative_to(root).parts
    with folder_at(root) as top, opened(top, above) as parent:
        with contextlib.suppress(FileExistsError):
            os.mkdir(last, 0o700, dir_fd=parent)
        with opened(parent, [last]) as number:
            yield number


@contextlib.contextmanager
def reading(folder: int, name: str) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """Open a regular file that has no other name. Raises OSError."""
    number = _open_in(folder, name, os.O_RDONLY | os.O_NONBLOCK)
    try:
        held = os.fstat(number)
        # One look says both that the name is this file and that it is the only
        # one, so a second name cannot be removed between two looks.
        named = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISREG(held.st_mode) or not os.path.samestat(held, named):
            raise OSError(errno.EINVAL, "not the file that was checked", name)
        if named.st_nlink != 1:
            raise OSError(errno.EMLINK, "a hardlink, a file with two names", name)
        with open(number, "rb", closefd=False) as content:
            yield content, named
    finally:
        os.close(number)
