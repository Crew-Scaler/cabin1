"""Publish candidates (unit P1, design 12 points 2 to 5 and 8).

The interface of ``submit``, ``approve`` and ``publish``; they need no Git of
their own.

``build`` takes the export: a seekable binary file with a tar archive of the
project folder. Members are named relative to that folder, with or without
"./"; the folder itself is "." or left out. The sender leaves out excluded
folders, so that they do not count against the limits; what it sends of them is
ignored. Nothing of a backup is used.

``submit``: ``build``, then what it checks itself (``changed_files`` and
``base_files`` for the scan, ``Candidate.items`` and ``blobs`` for the test
sandbox), then ``save``. Only a saved candidate can be loaded. ``base_findings``
is set before ``save`` with ``dataclasses.replace``. ``remove`` drops a candidate
that failed a check; ``sweep`` drops what an interrupted ``submit`` left.

``approve``: ``load``, ``diff``, ``hidden_characters`` and the fields.

``submit`` also sets ``tests`` then, to what the test sandbox found, as an
object that JSON can hold.

``publish``: ``load``, which computes the tree and the candidate hash again, then
the fields, ``changes`` and ``blobs``.

The candidate hash covers the repository (name and URL), base commit, tree,
target branch, commit message, and pull request title and text. ``ignored``,
``kept``, ``base_findings`` and ``tests`` are only shown: they are not covered.

A candidate is ``candidates/PROJECT/HASH``: ``candidate.json`` and a bare
repository with the new objects, which reads those of the base commit from the
mirror. Git runs on it without any settings of the host or the owner.
"""

# One file on purpose: unit P1 owns this module only.
# pylint: disable=too-many-lines
from __future__ import annotations

import contextlib
import dataclasses
import errno
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess  # nosec B404  # Git with fixed arguments, never a shell
import tarfile
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from cabin1 import contract, copy, execute, manifest, paths, repos, state

# The most bytes of one file that the Git hosting takes.
HOSTING_FILE_MAX = 100 * 1024**2
_GITLINK = "160000"
_LINK = "120000"
_MODES = ("100644", "100755", _LINK)
_DIGEST = r"[0-9a-f]{64}"
_OBJECT = r"[0-9a-f]{40}|[0-9a-f]{64}"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# How a pointer file of Git LFS starts; such a file is smaller than this.
_LFS_HEADS = (
    b"version https://git-lfs.github.com/spec/",
    b"version https://hawser.github.com/spec/",
)
_POINTER_MOST = 1024
# Links that are followed from a blocked one.
_FOLLOWED = 40
# Characters that show as nothing and are not of the categories below.
_INVISIBLE = frozenset("\u115f\u1160\u3164\uffa0")
_LINES_SHOWN = 20
# Git takes a file with a NUL byte this near its start for a binary one.
_BINARY_LOOK = 8000
# Endings of files whose content is not text. Only their content is left out of
# the diff: a NUL byte must not hide a script (design 13, the full diff).
_BINARY_ENDINGS = (
    "7z avif bin bmp bz2 class eot gif gz ico jar jpeg jpg mov mp3 mp4 otf pdf "
    "png tar tif tiff ttf wasm wav webm webp whl woff woff2 xz zip zst"
).split()
_HUNK = re.compile(rb"@@ -\S+ \+([0-9]+)(?:,([0-9]+))? @@")
# The whole environment of Git: nothing of the caller, the owner or the system.
_ENVIRONMENT = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/var/empty",
    "LANG": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_TERMINAL_PROMPT": "0",
}
# Beside the settings of repos, which turn off hooks, fsmonitor and filters.
_SETTINGS = (
    "core.excludesFile=/dev/null",
    "core.attributesFile=/dev/null",
    "core.ignorecase=false",
    "core.precomposeunicode=false",
)
_PLAIN = ("--no-color", "--no-ext-diff", "--no-textconv")


@dataclass(frozen=True)
class Proposal:
    """What the pull request says, and the branch that it targets."""

    branch: str
    message: str
    title: str
    body: str


@dataclass(frozen=True)
class Change:
    """One changed path; ``mode`` and ``blob`` are empty for a deletion."""

    path: str
    status: str  # added, modified or deleted
    mode: str
    blob: str


@dataclass(frozen=True)
# pylint: disable-next=too-many-instance-attributes  # what submit shows
class Candidate:
    """A candidate tree with what is shown about it.

    ``items`` is the whole tree; ``skipped`` marks what a seed does not copy.
    ``kept`` are new paths of the sandbox that were left out, with why the base
    commit is kept there. ``base_findings`` is the number of places the scan of
    ``submit`` found in the base commit, or None if it was not counted.
    ``tests`` is what its test sandbox found, or None if nothing was recorded.
    """

    digest: str  # the candidate hash
    project: str
    repo: str
    url: str
    ref: str  # that was seeded
    commit: str  # the base
    tree: str
    proposal: Proposal
    changes: tuple[Change, ...]
    items: tuple[manifest.Item, ...]
    ignored: tuple[str, ...]
    kept: tuple[tuple[str, str], ...]
    highlighted: tuple[str, ...]
    base_findings: int | None = None
    tests: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ChangedFile:
    """An added or modified file with its new content.

    The content of a link is its target. ``new_lines`` are the numbers, from 1,
    of the lines that the base commit does not have there, counted at newlines;
    of an added file all lines.
    """

    path: str
    status: str  # added or modified
    content: bytes
    new_lines: tuple[int, ...]


@dataclass(frozen=True)
class Hidden:
    """A hidden or bidirectional character in changed text.

    ``where`` is a path, or names the message, title or text. Line 0 is the name
    of an added file. ``lines`` are the first ones, ``count`` is of all.
    """

    where: str
    codepoint: str
    name: str
    count: int
    lines: tuple[int, ...]


# --- Errors ------------------------------------------------------------------


def _error(
    code: contract.Exit,
    message: str,
    next_step: str = contract.ASK_OWNER,
    **data: Any,
) -> contract.CabinError:
    return contract.CabinError(code, message, next=next_step, data=data)


def _printable(path: str) -> str:
    """Return a path that a result can hold, shortened."""
    return path.encode("utf-8", "backslashreplace").decode("utf-8")[:300]


def _unsafe(project: str, found: Sequence[paths.Problem]) -> contract.CabinError:
    shown = [
        {"path": _printable(one.path), "reason": one.reason} for one in found[:100]
    ]
    return _error(
        contract.Exit.REFUSED,
        f"Refused: {shown[0]['path']!r} ({shown[0]['reason']}).",
        execute.look(project),
        problems=shown,
    )


def _over(
    project: str, what: str, limit: int, name: str = "copy_out_max_bytes"
) -> contract.CabinError:
    return _error(
        contract.Exit.REFUSED,
        f"Refused: {what} more than {name} ({limit} bytes).",
        execute.look(project),
    )


def _stale(digest: str, why: str) -> contract.CabinError:
    """The error for a candidate that is not the one of its hash."""
    return _error(
        contract.Exit.APPROVAL,
        f"Candidate {digest[:12]} {why}; it has to be submitted again.",
    )


# --- Git ---------------------------------------------------------------------


def _command(git_dir: Path, args: Sequence[str]) -> list[str]:
    settings = [word for item in _SETTINGS for word in ("-c", item)]
    # pylint: disable-next=protected-access  # the settings of every host Git
    return repos._command((f"--git-dir={git_dir}", *settings, *args))


def _git(
    git_dir: Path,
    *args: str,
    stdin: bytes = b"",
    good: tuple[int, ...] = (0,),
    cwd: str = "/",
) -> bytes:
    """Run Git on a bare repository of a candidate; a failure is unexpected."""
    try:
        done = subprocess.run(  # nosec B603  # fixed program; values are checked
            _command(git_dir, args),
            env=_ENVIRONMENT,
            cwd=cwd,
            input=stdin,
            capture_output=True,
            timeout=state.load_limits().job_timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise _error(contract.Exit.TEMPORARY, "Git did not finish in time.") from error
    if done.returncode not in good:
        said = done.stderr.decode("utf-8", "replace")[-2000:]
        raise _error(
            contract.Exit.ERROR, "Git failed on a publish candidate.", stderr=said
        )
    return done.stdout


def _new_repository(folder: Path, repo: str, commit: str) -> Path:
    """Make a bare repository that reads the objects of the mirror."""
    target = folder / "repo.git"
    form = "sha256" if len(commit) == 64 else "sha1"
    args = ("init", "--quiet", "--bare", "--template=", f"--object-format={form}")
    _git(target, *args, str(target))
    info = target / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(f"{repos.mirror(repo) / 'objects'}\n", "utf-8")
    return target


def _unread(blob: str) -> contract.CabinError:
    return _error(contract.Exit.ERROR, f"The object {blob!r} cannot be read.")


@contextlib.contextmanager
def _reader(git_dir: Path) -> Iterator[Callable[[str], bytes]]:
    """Yield a function that returns the content of a blob."""
    command = _command(git_dir, ("cat-file", "--batch"))
    with repos.cat_file(command, _ENVIRONMENT, _OBJECT, _unread) as read:
        yield read


def _store(git_dir: Path, folder: Path, blobs_: Iterable[tuple[str, bytes]]) -> None:
    """Write blobs as they are; ``blobs_`` are object names and contents."""
    folder.mkdir()
    wanted, names = [], []
    for number, (blob, content) in enumerate(blobs_):
        (folder / str(number)).write_bytes(content)
        wanted.append(blob)
        names.append(f"{folder / str(number)}\n")
    args = ("hash-object", "-w", "--no-filters", "--stdin-paths")
    made = _git(git_dir, *args, stdin=os.fsencode("".join(names)))
    if made.decode("ascii").split() != wanted:
        raise _error(contract.Exit.ERROR, "Git stored other content than was read.")


def _write_tree(git_dir: Path, items: Sequence[manifest.Item]) -> str:
    """Build the tree of the items with ``mktree``, the deepest folders first."""
    if not items:
        return _git(git_dir, "mktree", "-z").decode("ascii").strip()
    folders: dict[str, list[bytes]] = {"": []}

    def add(path: str, mode: str, name: str) -> None:
        folder, _, last = path.rpartition("/")
        kind = {"040000": "tree", _GITLINK: "commit"}.get(mode, "blob")
        entry = f"{mode} {kind} {name}\t{last}\0"
        folders.setdefault(folder, []).append(entry.encode("utf-8", "surrogateescape"))

    for item in items:
        parts = item.path.split("/")
        for end in range(1, len(parts)):
            folders.setdefault("/".join(parts[:end]), [])
        add(item.path, item.mode, item.blob)
    levels: dict[int, list[str]] = {}
    for folder in folders:
        levels.setdefault(folder.count("/") + 1 if folder else 0, []).append(folder)
    root = ""
    for level in sorted(levels, reverse=True):
        given = b"".join(b"".join(folders[name]) + b"\0" for name in levels[level])
        made = _git(git_dir, "mktree", "-z", "--batch", stdin=given)
        for name, tree in zip(levels[level], made.decode("ascii").split()):
            if name:
                add(name, "040000", tree)
            else:
                root = tree
    return root


def _listed(repo: str, commit: str) -> tuple[manifest.Item, ...]:
    """Return every entry of a commit; only submodules are marked."""
    listing = repos.listing(repo, commit, state.load_limits().job_timeout_s)
    info = contract.SeedInfo(repo=repo, ref="", commit=commit)
    return manifest.from_tree(info, listing, lambda _: b"", ()).items


# --- The export --------------------------------------------------------------


@dataclass(frozen=True)
class _File:
    """A file or link of the export."""

    mode: str
    blob: str
    info: tarfile.TarInfo


@dataclass(frozen=True)
class _Export:
    """The checked export, while it is open."""

    files: dict[str, _File]
    content: Callable[[str], bytes]


def _bad_path(path: str) -> str | None:
    """Say why a text is not a path of a tree, beyond the rules of ``paths``."""
    if path.startswith("/"):
        return "absolute path"
    if any(part in ("", ".", "..") for part in path.split("/")):
        return "path with . or .. or an empty part"
    if _CONTROL.search(path):
        return "control character in the name"
    return None


def _name(project: str, info: tarfile.TarInfo) -> str | None:
    """Return the path of a member, or None for the project folder."""
    if info.name == "." and info.isdir():
        return None
    name = info.name.removeprefix("./")
    wrong = _bad_path(name)
    if wrong is None and info.issym() and _CONTROL.search(info.linkname):
        wrong = "control character in the link"
    if wrong:
        raise _unsafe(project, [paths.Problem(name, wrong)])
    return name


def _content(archive: tarfile.TarFile, info: tarfile.TarInfo) -> bytes:
    """Return the content of a file, or the target of a link."""
    if info.issym():
        return info.linkname.encode("utf-8", "surrogateescape")
    handle = archive.extractfile(info)
    data = b"" if handle is None else handle.read()
    if handle is None or len(data) != info.size:
        raise tarfile.ReadError("a file is cut off")
    return data


def _member(
    project: str, archive: tarfile.TarFile, info: tarfile.TarInfo, commit: str
) -> _File:
    path = info.name.removeprefix("./")
    if info.isreg() and info.size > HOSTING_FILE_MAX:
        reason = f"larger than the Git hosting takes ({HOSTING_FILE_MAX} bytes)"
        raise _unsafe(project, [paths.Problem(path, reason)])
    mode = _LINK if info.issym() else "100755" if info.mode & 0o100 else "100644"
    return _File(mode, manifest.blob_hash(_content(archive, info), commit), info)


def _checked(
    project: str, members: Iterator[tarfile.TarInfo], limits: contract.Limits
) -> Iterator[tuple[str, tarfile.TarInfo]]:
    """Yield each member with its path, within the limits of an export."""
    sandbox = contract.sandbox_name(project)
    names: list[str] = []
    total = 0
    for info in members:
        # pylint: disable-next=protected-access  # the limits of cp
        copy._check_reach(sandbox, info, limits)
        if info.isreg() and info.size > limits.publish_max_file_bytes:
            most = limits.publish_max_file_bytes
            raise _over(project, "a file is", most, "publish_max_file_bytes")
        total += info.size if info.isreg() else 0
        if total > limits.copy_out_max_bytes:
            what = "the unpacked files are together"
            raise _over(project, what, limits.copy_out_max_bytes)
        path = _name(project, info)
        if path is not None:
            names.append(path)
            yield path, info
    most = limits.copy_out_max_entries
    if paths.tree_size(names, most) > most:
        raise _error(
            contract.Exit.REFUSED,
            f"Refused: the export has more than copy_out_max_entries ({most}).",
            execute.look(project),
        )


def _members(
    project: str,
    opened: tuple[tarfile.TarFile, Iterator[tarfile.TarInfo]],
    seeded: manifest.Manifest,
    limits: contract.Limits,
) -> dict[str, _File]:
    """Check every member and return the files and links that count."""
    archive, members = opened
    excluded = manifest.excluded_names()
    known = {item.path for item in seeded.seeded()}
    entries: list[paths.Entry] = []
    files: dict[str, _File] = {}
    for path, info in _checked(project, members, limits):
        if path not in known and manifest.is_excluded(path, excluded):
            continue
        kind = copy._kind(info)  # pylint: disable=protected-access
        entries.append(paths.Entry(path, kind, info.linkname))
        if kind in ("file", "symlink"):
            files[path] = _member(project, archive, info, seeded.commit)
    found = paths.problems(entries)
    if found:
        raise _unsafe(project, found)
    return files


@contextlib.contextmanager
def _export(
    project: str, data: BinaryIO, seeded: manifest.Manifest
) -> Iterator[_Export]:
    """Check the export; nothing of it is unpacked."""
    limits = state.load_limits()
    sandbox = contract.sandbox_name(project)
    if data.seek(0, os.SEEK_END) > limits.copy_out_max_bytes:
        raise _over(project, "the export is", limits.copy_out_max_bytes)
    # pylint: disable-next=protected-access  # safe headers before tarfile reads
    copy._scan(sandbox, data, limits.copy_out_max_entries)
    try:
        # Keeps no members in memory. This function is only used with "with".
        # pylint: disable-next=protected-access,contextmanager-generator-missing-cleanup
        with copy._archive(data) as (archive, members):
            files = _members(project, (archive, members), seeded, limits)
            yield _Export(files, lambda path: _content(archive, files[path].info))
    except (tarfile.TarError, ValueError, EOFError, RecursionError) as error:
        # pylint: disable-next=protected-access  # as for every export
        raise copy._unreadable(sandbox, "something that is not an archive") from error


# --- Rules -------------------------------------------------------------------


Pattern = tuple[str, ...]


def _folded(text: str) -> str:
    """Return what names that differ only by case or normalization share."""
    return paths._folded(text)  # pylint: disable=protected-access


def _patterns() -> tuple[list[Pattern], list[Pattern]]:
    """Return the blocked and the highlighted paths of the release."""
    path = contract.share_dir() / "blocked-paths.json"
    data = json.loads(path.read_text("utf-8"))
    if data.get("format") != contract.FORMAT:
        raise ValueError("unknown format of blocked-paths.json")
    blocked, highlighted = (
        [tuple(_folded(item).strip("/").split("/")) for item in data[name]]
        for name in ("blocked", "highlighted")
    )
    return blocked, highlighted


def _matches(path: str, patterns: Iterable[Pattern]) -> bool:
    """Tell whether a path is at, below or in place of a listed one.

    A pattern is found at any depth. A file or link that has the name of a
    leading folder of a pattern is in its place.
    """
    parts = _folded(path).split("/")
    for pattern in patterns:
        for start in range(len(parts)):
            stop = start + len(pattern)
            window = parts[start:stop]
            whole = len(window) == len(pattern) or start + len(window) == len(parts)
            if whole and all(map(fnmatch.fnmatchcase, window, pattern)):
                return True
    return False


def _aliases(
    base: Mapping[str, manifest.Item],
    blocked: Sequence[Pattern],
    read: Callable[[str], bytes],
) -> list[str]:
    """Return where the blocked links of the base commit lead."""
    found = []
    for path, item in base.items():
        if item.mode != _LINK or not _matches(path, blocked):
            continue
        for _ in range(_FOLLOWED):
            target = read(item.blob).decode("utf-8", "surrogateescape")
            path = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
            if path in (".", "..") or path.startswith(("/", "../")):
                break
            found.append(_folded(path))
            onward = base.get(path)
            if onward is None or onward.mode != _LINK:
                break
            item = onward
    return found


def _tree_problems(
    items: Iterable[manifest.Item], read: Callable[[str], bytes]
) -> list[paths.Problem]:
    """Apply the publishing rules to a tree."""
    entries = []
    for item in items:
        if item.mode == _LINK:
            target = read(item.blob).decode("utf-8", "surrogateescape")
            entries.append(paths.Entry(item.path, "symlink", target))
        else:
            entries.append(paths.Entry(item.path, "file"))
    return paths.problems(entries)


def _apply(
    project: str,
    base: Mapping[str, manifest.Item],
    changes: Mapping[str, tuple[str, str] | None],
) -> tuple[dict[str, manifest.Item], tuple[Change, ...]]:
    """Put the changes into the base tree; new paths come last."""
    final = dict(base)
    made = []
    for path, new in sorted(changes.items()):
        before = base.get(path)
        wrong = _bad_path(path)
        above = (path[:at] for at, letter in enumerate(path) if letter == "/")
        if any(at in base and base[at].mode == _GITLINK for at in above):
            wrong = "a change to a submodule"
        elif before is not None and before.skipped:
            wrong = "kept from the base commit"
        elif new is None and before is None:
            wrong = "not in the base commit"
        elif new is not None and (
            new[0] not in _MODES or not re.fullmatch(_OBJECT, new[1])
        ):
            wrong = "not a file or link"
        if wrong:
            raise _unsafe(project, [paths.Problem(path, wrong)])
        if new is None:
            del final[path]
            made.append(Change(path, "deleted", "", ""))
        else:
            final[path] = manifest.Item(path, *new)
            made.append(Change(path, "added" if before is None else "modified", *new))
    return final, tuple(made)


def _assemble(
    project: str,
    git_dir: Path,
    items: Sequence[manifest.Item],
    changes: Mapping[str, tuple[str, str] | None],
) -> tuple[tuple[manifest.Item, ...], tuple[Change, ...]]:
    """Return the candidate tree and its changes, or refuse them."""
    base = {item.path: item for item in items}
    final, made = _apply(project, base, changes)
    blocked = _patterns()[0]
    with _reader(git_dir) as read:
        aliases = _aliases(base, blocked, read)
        refused = [
            change.path
            for change in made
            if _matches(change.path, blocked)
            or any(f"{_folded(change.path)}/".startswith(f"{a}/") for a in aliases)
        ]
        if refused:
            shown = [_printable(path) for path in refused[:100]]
            raise _error(
                contract.Exit.REFUSED,
                f"Refused: {shown[0]!r} is a blocked control path.",
                execute.look(project),
                blocked=shown,
            )
        # What the base commit already had does not stop a candidate.
        before = set(_tree_problems(base.values(), read))
        found = [p for p in _tree_problems(final.values(), read) if p not in before]
    if found:
        raise _unsafe(project, found)
    return tuple(final[path] for path in sorted(final)), made


# --- Building ----------------------------------------------------------------


def _folder(project: str) -> Path:
    if not contract.valid_project(project):
        raise ValueError("unsafe or invalid project name")
    return contract.paths().candidates / project


@contextlib.contextmanager
def _draft(project: str) -> Iterator[Path]:
    """Yield a new folder to build in, and remove it afterwards."""
    folder = _folder(project) / f".draft-{contract.new_id()}"
    try:
        for part in (folder.parent.parent, folder.parent, folder):
            part.mkdir(mode=0o700, parents=True, exist_ok=True)
        yield folder
    except OSError as error:
        if error.errno not in (errno.ENOSPC, errno.EDQUOT):
            raise
        raise _error(
            contract.Exit.PREREQUISITE, "Not enough disk space for a candidate."
        ) from error
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _same_commit(seeded: manifest.Manifest) -> None:
    """Refuse a manifest that does not list what the base commit holds."""
    listed = [
        sorted((item.path, item.mode, item.blob) for item in items)
        for items in (seeded.items, _listed(seeded.repo, seeded.commit))
    ]
    if listed[0] != listed[1]:
        raise _error(
            contract.Exit.ERROR, "The seed manifest does not match its base commit."
        )


def _ignored(
    git_dir: Path,
    work: Path,
    seeded: manifest.Manifest,
    added: Sequence[str],
) -> set[str]:
    """Return the new paths that the base commit's ``.gitignore`` files match.

    Git reads them from a folder that holds nothing but those files, which come
    from the mirror.
    """
    if not added:
        return set()
    work.mkdir()
    with repos.blobs(seeded.repo) as read:
        for item in seeded.seeded():
            parts = item.path.split("/")
            if parts[-1] != ".gitignore" or not item.mode.startswith("100"):
                continue
            if _bad_path(item.path) or ".git" in map(_folded, parts):
                continue
            target = work / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(read(item.blob))
    # "./" keeps a name that starts with ":" from being read as pathspec magic.
    asked = b"".join(f"./{path}\0".encode() for path in added)
    args = (f"--work-tree={work}", "check-ignore", "--no-index", "-z", "--stdin")
    found = _git(git_dir, *args, stdin=asked, good=(0, 1), cwd=str(work))
    return {name.decode()[2:] for name in found.split(b"\0")[:-1]}


def _no_pointers(project: str, sent: _Export, wanted: Iterable[str]) -> None:
    """Refuse new pointer files of Git LFS, broken or not.

    cabin1 uploads no LFS content, so none of them would have any behind it.
    """
    found = []
    for path in wanted:
        file = sent.files[path]
        if file.mode != _LINK and file.info.size < _POINTER_MOST:
            if sent.content(path).startswith(_LFS_HEADS):
                reason = "a Git LFS pointer that is broken or has no content"
                found.append(paths.Problem(path, reason))
    if found:
        raise _unsafe(project, found)


@dataclass(frozen=True)
class _Difference:
    """What the export changes, with its new blobs stored."""

    changes: dict[str, tuple[str, str] | None]
    ignored: tuple[str, ...]
    kept: tuple[tuple[str, str], ...]


def _difference(
    project: str, draft: Path, seeded: manifest.Manifest, export: BinaryIO
) -> _Difference:
    git_dir = draft / "repo.git"
    with _export(project, export, seeded) as sent:
        current = {path: (file.mode, file.blob) for path, file in sent.files.items()}
        delta = manifest.diff(seeded, current, manifest.excluded_names())
        modules = [p for p, item in delta.conflicts if item.skipped == "submodule"]
        if modules:
            found = [paths.Problem(p, "a change to a submodule") for p in modules]
            raise _unsafe(project, found)
        ignored = _ignored(git_dir, draft / "rules", seeded, delta.added)
        wanted = [p for p in (*delta.added, *delta.modified) if p not in ignored]
        _no_pointers(project, sent, wanted)
        blobs_ = ((sent.files[p].blob, sent.content(p)) for p in wanted)
        _store(git_dir, draft / "blobs", blobs_)
        changes: dict[str, tuple[str, str] | None] = {p: current[p] for p in wanted}
    changes.update(dict.fromkeys(delta.deleted))
    kept = tuple((path, item.skipped) for path, item in delta.conflicts)
    return _Difference(changes, tuple(sorted(ignored)), kept)


def _digest(repo: str, url: str, commit: str, tree: str, proposal: Proposal) -> str:
    """Return the candidate hash."""
    covered = {
        "format": contract.FORMAT,
        "repo": repo,
        "url": url,
        "commit": commit,
        "tree": tree,
        **dataclasses.asdict(proposal),
    }
    text = json.dumps(covered, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _highlighted(changes: Iterable[Change]) -> tuple[str, ...]:
    patterns = _patterns()[1]
    return tuple(c.path for c in changes if _matches(c.path, patterns))


def _place(draft: Path, digest: str) -> None:
    """Move the repository of a draft to its candidate."""
    final = draft.parent / digest
    final.mkdir(mode=0o700, exist_ok=True)
    if (final / "repo.git").exists():
        os.rename(final / "repo.git", draft / "old.git")
    os.rename(draft / "repo.git", final / "repo.git")


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def build(
    project: str,
    seeded: manifest.Manifest,
    export: BinaryIO,
    proposal: Proposal,
    warnings: list[str],
) -> Candidate:
    """Check an export against the seed manifest and build the candidate tree.

    Raises ``CabinError`` and leaves nothing if the export or a change is not to
    be published: exit code 8, 6 for what is not an archive. The candidate has
    no record until ``save``.
    """
    approved = repos.lookup(seeded.repo, warnings)
    _same_commit(seeded)
    with _draft(project) as draft:
        git_dir = _new_repository(draft, seeded.repo, seeded.commit)
        delta = _difference(project, draft, seeded, export)
        items, changes = _assemble(project, git_dir, seeded.items, delta.changes)
        tree = _write_tree(git_dir, items)
        digest = _digest(seeded.repo, approved.url, seeded.commit, tree, proposal)
        _place(draft, digest)
    return Candidate(
        digest=digest,
        project=project,
        repo=seeded.repo,
        url=approved.url,
        ref=seeded.ref,
        commit=seeded.commit,
        tree=tree,
        proposal=proposal,
        changes=changes,
        items=items,
        ignored=delta.ignored,
        kept=delta.kept,
        highlighted=_highlighted(changes),
    )


# --- Stored candidates -------------------------------------------------------


def _git_dir(candidate: Candidate) -> Path:
    return _folder(candidate.project) / candidate.digest / "repo.git"


def _record(project: str, digest: str) -> Path:
    if not re.fullmatch(_DIGEST, digest):
        raise _error(contract.Exit.INVALID, "That is not a candidate hash.")
    return _folder(project) / digest / "candidate.json"


def save(candidate: Candidate) -> None:
    """Record a candidate that ``build`` returned, so that it can be loaded."""
    record = {
        "format": contract.FORMAT,
        "hash": candidate.digest,
        "project": candidate.project,
        "repo": candidate.repo,
        "url": candidate.url,
        "ref": candidate.ref,
        "commit": candidate.commit,
        "tree": candidate.tree,
        **dataclasses.asdict(candidate.proposal),
        "changes": [[c.path, c.mode, c.blob] for c in candidate.changes],
        "skipped": [[i.path, i.skipped] for i in candidate.items if i.skipped],
        "ignored": list(candidate.ignored),
        "kept": [list(pair) for pair in candidate.kept],
        "base_findings": candidate.base_findings,
        "tests": None if candidate.tests is None else dict(candidate.tests),
    }
    state.write_record(_record(candidate.project, candidate.digest), record)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("not a text")
    return value


def _rows(value: Any, width: int) -> list[list[str]]:
    if not isinstance(value, list) or not all(
        isinstance(row, list) and len(row) == width for row in value
    ):
        raise TypeError("not a list of rows")
    return [[_text(part) for part in row] for row in value]


def _count(value: Any) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise TypeError("not a count")
    return value


def _results(value: Any) -> dict[str, Any] | None:
    if value is not None and not isinstance(value, dict):
        raise TypeError("not an object")
    return value


@dataclass(frozen=True)
class _Stored:
    """A record with the types that it needs; nothing in it is trusted yet."""

    candidate: Candidate  # without items, changes and highlighted
    changes: dict[str, tuple[str, str] | None]
    skipped: dict[str, str]


def _parse(record: Mapping[str, Any]) -> _Stored:
    names = ("hash", "project", "repo", "url", "ref", "commit", "tree")
    digest, project, repo, url, ref, commit, tree = (
        _text(record[name]) for name in names
    )
    fields = dataclasses.fields(Proposal)
    proposal = Proposal(*(_text(record[field.name]) for field in fields))
    candidate = Candidate(
        digest,
        project,
        repo,
        url,
        ref,
        commit,
        tree,
        proposal,
        changes=(),
        items=(),
        ignored=tuple(_text(path) for path in record["ignored"]),
        kept=tuple((path, why) for path, why in _rows(record["kept"], 2)),
        highlighted=(),
        base_findings=_count(record["base_findings"]),
        tests=_results(record["tests"]),
    )
    changes: dict[str, tuple[str, str] | None] = {
        path: (mode, blob) if mode or blob else None
        for path, mode, blob in _rows(record["changes"], 3)
    }
    skipped = {row[0]: row[1] for row in _rows(record["skipped"], 2)}
    return _Stored(candidate, changes, skipped)


def _check_blobs(git_dir: Path, stored: _Stored) -> None:
    """Refuse new content that is no longer what its name says."""
    changed = _stale(stored.candidate.digest, "no longer has the content it had")
    try:
        with _reader(git_dir) as read:
            for new in stored.changes.values():
                if new and manifest.blob_hash(read(new[1]), new[1]) != new[1]:
                    raise changed
    except (contract.CabinError, OSError) as error:
        raise changed from error


def load(project: str, digest: str, warnings: list[str]) -> Candidate:
    """Return a saved candidate, computed again from what is stored.

    Exit code 4 if there is none; 9 if what is stored does not give this hash,
    or the repository has another URL now; 8 if it breaks the rules.
    """
    path = _record(project, digest)
    record = state.read_record(path, warnings)
    if record is None:
        raise _error(
            contract.Exit.NOT_FOUND,
            f"Project {project} has no candidate {digest[:12]}.",
        )
    try:
        stored = _parse(record)
    except (KeyError, TypeError, ValueError) as error:
        raise _stale(digest, "has a damaged record") from error
    found = stored.candidate
    if (found.digest, found.project) != (digest, project):
        raise _stale(digest, "has the record of another candidate")
    if repos.lookup(found.repo, warnings).url != found.url:
        raise _stale(digest, "was made for another URL of the repository")
    git_dir = _git_dir(found)
    _check_blobs(git_dir, stored)
    base = tuple(
        dataclasses.replace(item, skipped=stored.skipped.get(item.path, item.skipped))
        for item in _listed(found.repo, found.commit)
    )
    items, changes = _assemble(project, git_dir, base, stored.changes)
    tree = _write_tree(git_dir, items)
    again = _digest(found.repo, found.url, found.commit, tree, found.proposal)
    if tree != found.tree or again != digest:
        raise _stale(digest, "does not give its hash")
    return dataclasses.replace(
        found, items=items, changes=changes, highlighted=_highlighted(changes)
    )


def remove(project: str, digest: str) -> None:
    """Remove a candidate; a missing one is fine."""
    path = _record(project, digest)
    state.delete_record(path)
    if path.parent.is_dir():
        shutil.rmtree(path.parent)


def sweep(project: str) -> None:
    """Remove unfinished candidates. The caller holds the project alone."""
    folder = _folder(project)
    if not folder.is_dir():
        return
    for child in folder.iterdir():
        unfinished = (
            child.name.startswith(".draft-") or not (child / "candidate.json").is_file()
        )
        if unfinished and child.is_dir():  # Finder may leave files of its own
            shutil.rmtree(child)


# --- Reading a candidate -----------------------------------------------------


@contextlib.contextmanager
def blobs(candidate: Candidate) -> Iterator[Callable[[str], bytes]]:
    """Yield a function that reads a blob of ``items`` or ``changes``."""
    with _reader(_git_dir(candidate)) as read:
        yield read


def _new_lines(git_dir: Path, old: str, new: str) -> tuple[int, ...]:
    """Return the numbers of the lines that a diff of two blobs adds."""
    if old == new:
        return ()
    said = _git(git_dir, "diff", *_PLAIN, "--text", "--unified=0", old, new)
    found: list[int] = []
    for line in said.split(b"\n"):
        hunk = _HUNK.match(line)
        if hunk:
            start = int(hunk[1])
            found.extend(range(start, start + int(hunk[2] or 1)))
    return tuple(found)


def changed_files(candidate: Candidate) -> Iterator[ChangedFile]:
    """Yield each added or modified file, one at a time."""
    git_dir = _git_dir(candidate)
    base = {item.path: item.blob for item in _listed(candidate.repo, candidate.commit)}
    with _reader(git_dir) as read:
        for change in candidate.changes:
            if change.status == "deleted":
                continue
            content = read(change.blob)
            if change.status == "added":
                count = content.count(b"\n") + (content[-1:] not in (b"", b"\n"))
                lines = tuple(range(1, count + 1))
            else:
                lines = _new_lines(git_dir, base[change.path], change.blob)
            yield ChangedFile(change.path, change.status, content, lines)


def base_files(repo: str, commit: str) -> Iterator[tuple[str, bytes]]:
    """Yield path and content of every file and link of a commit of the mirror.

    Also of those that are not seeded; a submodule has no content. A path that
    is not UTF-8 keeps surrogate escapes.
    """
    items = _listed(repo, commit)
    with repos.blobs(repo) as read:
        for item in items:
            if item.mode != _GITLINK:
                yield item.path, read(item.blob)


def _named_binary(path: str) -> bool:
    """Tell whether the name of a file says that it is not text."""
    stem, dot, ending = path.rpartition("/")[2].rpartition(".")
    return bool(stem and dot) and ending.lower() in _BINARY_ENDINGS


def _show_as_text(git_dir: Path) -> None:
    """Tell Git to take every file for text, but those named as binary."""
    lines = ["* diff"]
    for ending in _BINARY_ENDINGS:
        letters = "".join(
            f"[{letter}{letter.upper()}]" if letter.isalpha() else letter
            for letter in ending
        )
        lines.append(f"*.{letters} -diff")
    (git_dir / "info").mkdir(mode=0o700, exist_ok=True)
    (git_dir / "info" / "attributes").write_text("\n".join(lines) + "\n", "ascii")


def diff(candidate: Candidate) -> str:
    """Return the full diff from the base commit, as Git writes it.

    A binary file is only named. The text is not safe for a terminal.
    """
    args = ("diff-tree", "-r", "-p", "--no-renames", "--full-index", *_PLAIN)
    _show_as_text(_git_dir(candidate))
    said = _git(_git_dir(candidate), *args, candidate.commit, candidate.tree)
    return said.decode("utf-8", "replace")


def _is_hidden(letter: str) -> bool:
    if letter == "\t":
        return False
    if unicodedata.category(letter) in ("Cc", "Cf", "Zl", "Zp"):
        return True
    return letter in _INVISIBLE or "\U000e0100" <= letter <= "\U000e01ef"


class _Found:
    """The hidden characters, one entry for each place and character."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], tuple[int, list[int]]] = {}

    def look(self, where: str, number: int, line: str, controls: bool = True) -> None:
        """Note what one line holds."""
        for letter in line:
            if not _is_hidden(letter):
                continue
            if not controls and unicodedata.category(letter) == "Cc":
                continue
            count, lines = self.entries.get((where, letter), (0, []))
            if number not in lines and len(lines) < _LINES_SHOWN:
                lines.append(number)
            self.entries[where, letter] = (count + 1, lines)

    def result(self) -> tuple[Hidden, ...]:
        """Return what was noted."""
        return tuple(
            Hidden(
                where,
                f"U+{ord(letter):04X}",
                unicodedata.name(letter, "control character"),
                count,
                tuple(lines),
            )
            for (where, letter), (count, lines) in self.entries.items()
        )


def hidden_characters(candidate: Candidate) -> tuple[Hidden, ...]:
    """Find hidden and bidirectional characters in the changed text.

    Looks at the new and changed lines, the names of added files, the commit
    message and the pull request title and text. In a binary file control
    characters are not listed.
    """
    found = _Found()
    for file in changed_files(candidate):
        if file.status == "added":
            found.look(file.path, 0, file.path)
        lines = file.content.split(b"\n")
        controls = not _named_binary(file.path)
        for number in file.new_lines:
            line = lines[number - 1].decode("utf-8", "replace").removesuffix("\r")
            if number == 1:
                line = line.removeprefix("\ufeff")  # a byte order mark
            found.look(file.path, number, line, controls)
    texts = (
        ("commit message", candidate.proposal.message),
        ("pull request title", candidate.proposal.title),
        ("pull request text", candidate.proposal.body),
    )
    for where, text in texts:
        for number, line in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
            found.look(where, number, line)
    return found.result()
