"""``cabin1 cp`` and streaming files to and from a sandbox (unit C7).

Files travel as a tar stream through ``sbx exec -i``, belong to the sandbox
user, and get their final name only when complete. A path in the sandbox is
relative to the folder where ``exec`` runs its commands.

The host side of ``cp`` is only the staging folder of the project: an agent may
run ``cp`` without a prompt, so it must neither overwrite the owner's files nor
send them into a sandbox. Host files are reached from open folders, one name at
a time, and no symbolic link is followed.

Everything that comes out of a sandbox is untrusted. The headers of the archive
are walked here before ``tarfile`` reads any of them, because what it refuses
depends on the release of Python. Members are then read one at a time, checked
with the limits and the rules of publishing before anything is written, and
written file by file.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import errno
import functools
import os
import shutil
import stat
import tarfile
import tempfile
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, NoReturn, cast

from cabin1 import contract, execute, paths, sbx, state

# The exit status with which the packing script says that there is no source.
_MISSING = 44
# The most bytes of one pax or long-name header of an export.
_HEADER_MAX = 64 * 1024
# The headers that describe the member after them; tarfile reads both pax
# types alike.
_EXTENDED = {
    tarfile.XHDTYPE: "pax",
    tarfile.SOLARIS_XHDTYPE: "pax",
    tarfile.GNUTYPE_LONGNAME: "name",
    tarfile.GNUTYPE_LONGLINK: "link",
}
# The pax records of the one sparse format that is accepted (0.1).
_SPARSE = frozenset(
    b"GNU.sparse." + name
    for name in (b"map", b"size", b"realsize", b"name", b"numblocks")
)
# Makes the error for an archive from what was sent.
_Odd = Callable[[str], contract.CabinError]

# The three scripts run with the Python of the sandbox image, isolated (-I), so
# that no file of the project is imported as a module. Extracting as the sandbox
# user makes the files its own; the archive carries no owner.
# Arguments: destination folder, temporary name in it, number of entries.
_UNPACK = """
import os, shutil, sys, tarfile
stage = os.path.join(sys.argv[1], sys.argv[2])
os.makedirs(stage)
try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        archive.extractall(stage, filter="data")
        complete = len(archive.getmembers()) == int(sys.argv[3])
    if not complete:
        sys.exit("The copy did not arrive completely.")
except BaseException:
    shutil.rmtree(stage, ignore_errors=True)
    raise
"""
# Arguments: destination folder, temporary name in it.
_MOVE = """
import os, shutil, sys
destination = sys.argv[1]
stage = os.path.join(destination, sys.argv[2])
for folder, folders, files in os.walk(stage):
    target = os.path.join(destination, os.path.relpath(folder, stage))
    links = [n for n in folders if os.path.islink(os.path.join(folder, n))]
    folders[:] = [n for n in folders if n not in links]
    for name in folders:
        os.makedirs(os.path.join(target, name), exist_ok=True)
    for name in links + files:
        os.replace(os.path.join(folder, name), os.path.join(target, name))
shutil.rmtree(stage)
"""
# Argument: the file or folder to copy, which becomes the entry ".".
_PACK = f"""
import os, sys, tarfile
if not os.path.lexists(sys.argv[1]):
    sys.exit({_MISSING})
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
    archive.add(sys.argv[1], arcname=".")
"""

# Makes the error for a host path from why it is refused, without a period.
_Refuse = Callable[[str], contract.CabinError]


def _missing(message: str, next_step: str = contract.ASK_OWNER) -> contract.CabinError:
    return contract.CabinError(contract.Exit.NOT_FOUND, message, next=next_step)


def _taken(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.CONFLICT, message, next=contract.ASK_OWNER)


def _invalid(why: str) -> contract.CabinError:
    return paths.refusal(f"{why}.")


def _unreadable(sandbox: str, why: str) -> contract.CabinError:
    project = contract.project_of(sandbox)
    return contract.CabinError(
        contract.Exit.COMMAND_FAILED,
        f"The sandbox sent {why}; nothing was written.",
        next=execute.look(project) if project else contract.ASK_OWNER,
    )


def _over(sandbox: str, what: str, name: str, limit: int) -> contract.CabinError:
    """The error for what passes a limit of the owner; ``what`` ends before it."""
    project = contract.project_of(sandbox)
    unit = " bytes" if name.endswith("_bytes") else ""
    return contract.CabinError(
        contract.Exit.REFUSED,
        f"Nothing was written: {what} more than {name} ({limit}{unit}).",
        next=execute.look(project) if project else contract.ASK_OWNER,
    )


def _printable(path: str) -> str:
    """Return a path that a result can hold, shortened."""
    text = path.encode("utf-8", "backslashreplace").decode("utf-8")
    return text if len(text) <= 300 else f"{text[:300]}..."


def _unsafe(found: Sequence[paths.Problem], refuse: _Refuse = _invalid) -> NoReturn:
    first = found[0]
    shown = _printable(first.path)
    error = refuse(f"Not copied: {shown!r} is refused ({first.reason})")
    error.data["problems"] = [
        {"path": _printable(p.path), "reason": p.reason} for p in found[:100]
    ]
    raise error


# --- On the host ------------------------------------------------------------


@contextlib.contextmanager
def _host(
    shown: Path, refuse: _Refuse, hint: str = "", kind: str = "file"
) -> Iterator[None]:
    """Turn a failure to use a host path into the error of the copy."""
    try:
        yield
    except (FileNotFoundError, NotADirectoryError):
        raise _missing(f"There is no {kind} {shown}{hint}.") from None
    except OSError as error:
        raise refuse(f"{shown} cannot be used: {error.strerror}") from error


def _staged(project: str) -> tuple[Path, _Refuse, str]:
    """Return the staging folder, its refusal and what names it when missing."""
    folder = contract.paths().staging(project)
    refuse = functools.partial(paths.off_limits, folder=folder)
    return folder, refuse, f"; cp uses the staging folder {folder}"


@contextlib.contextmanager
def _in_staging(project: str, parts: Sequence[str]) -> Iterator[int]:
    """Open a folder in the staging folder of a project that exists."""
    # An unknown project gets no folder. The record is not read: ``cp`` comes here
    # before ``recovery.prepare``, which rebuilds a damaged one.
    if project not in state.list_projects():
        raise _missing(f"There is no project {project}.", "cabin1 status --json")
    folder, refuse, hint = _staged(project)
    with _host(folder.joinpath(*parts), refuse, hint, "folder"):
        with paths.staging(project) as top, paths.opened(top, parts) as found:
            number = os.dup(found)
    try:
        yield number
    finally:
        os.close(number)


# --- In the sandbox ---------------------------------------------------------


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _run(
    ctx: contract.Context,
    sandbox: str,
    argv: Sequence[str],
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    missing: str | None = None,
) -> None:
    """Run one script; raise 7 or 6 if it did not end well.

    ``cp`` has the time limit of ``exec``; longer work has that of a job.
    """
    limits = state.load_limits()
    short = ctx.command.name == "cp"
    timeout_s = limits.exec_timeout_s if short else limits.job_timeout_s
    done: sbx.Completed = execute.run_inside(
        ctx, sandbox, argv, timeout_s, stdin, stdout
    )
    project = contract.project_of(sandbox)
    on_error = execute.look(project) if project else contract.ASK_OWNER
    if missing and done.exit_code == _MISSING and not done.timed_out:
        raise _missing(missing, on_error)
    execute.require_success(done, on_error, on_error)


def _step(ctx: contract.Context, name: str) -> None:
    if ctx.command.name == "cp":
        ctx.step(name)


# --- Into the sandbox -------------------------------------------------------


@dataclass(frozen=True)
class _Item:
    """A host entry that goes into the sandbox."""

    parts: tuple[str, ...]  # below the folder that is open
    name: str  # below the destination
    kind: str  # of a paths.Entry
    target: str = ""  # of a link


@dataclass(frozen=True)
class _Upload:
    """What goes into the sandbox, checked."""

    root: Callable[[], contextlib.AbstractContextManager[int]]  # opens the folder
    shown: Path  # that folder, for messages
    refuse: _Refuse
    items: list[_Item]
    destination: PurePosixPath
    files: list[str]


def _look(folder: int, parts: tuple[str, ...], name: str) -> _Item:
    """Describe the last of ``parts``, in its open folder, for the link checks."""
    entry = parts[-1]
    info = os.stat(entry, dir_fd=folder, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        return _Item(parts, name, "symlink", os.readlink(entry, dir_fd=folder))
    if stat.S_ISDIR(info.st_mode):
        return _Item(parts, name, "dir")
    if not stat.S_ISREG(info.st_mode):
        return _Item(parts, name, "other")
    return _Item(parts, name, "hardlink" if info.st_nlink > 1 else "file")


def _describe(top: int, parts: tuple[str, ...], name: str) -> _Item:
    """Describe what ``parts`` lead to; no names mean the folder ``top``."""
    if not parts:
        return _Item((), name, "dir")
    with paths.opened(top, parts[:-1]) as folder:
        return _look(folder, parts, name)


def _tree(top: int, parts: tuple[str, ...]) -> list[_Item]:
    """Describe everything below a folder; linked folders are not entered."""
    items: list[_Item] = []
    todo: deque[tuple[str, ...]] = deque([()])
    while todo:
        below = todo.popleft()
        with paths.opened(top, parts + below) as folder:
            for entry in sorted(os.listdir(folder)):
                path = (*below, entry)
                items.append(_look(folder, parts + path, "/".join(path)))
                if items[-1].kind == "dir":
                    todo.append(path)
    return items


def _upload(
    root: Callable[[], contextlib.AbstractContextManager[int]],
    shown: Path,
    refuse: _Refuse,
    items: list[_Item],
    destination: PurePosixPath,
) -> _Upload:
    """Refuse unsafe names and links before anything is sent."""
    found = paths.link_problems(paths.Entry(i.name, i.kind, i.target) for i in items)
    if found:
        _unsafe(found, refuse)
    files = [str(destination / i.name) for i in items if i.kind != "dir"]
    return _Upload(root, shown, refuse, items, destination, files)


def _add(archive: tarfile.TarFile, top: int, item: _Item) -> None:
    """Add one entry without an owner; OSError if it is no longer as checked."""
    member = tarfile.TarInfo(item.name)
    if item.kind == "dir":
        with paths.opened(top, item.parts) as number:
            info = os.fstat(number)
        member.type = tarfile.DIRTYPE
        member.mode = info.st_mode & 0o777
        member.mtime = int(info.st_mtime)
        archive.addfile(member)
        return
    with paths.opened(top, item.parts[:-1]) as folder:
        if item.kind == "symlink":
            if os.readlink(item.parts[-1], dir_fd=folder) != item.target:
                raise OSError(errno.EINVAL, "the link was changed after the check")
            member.type = tarfile.SYMTYPE
            member.linkname = item.target
            member.mode = 0o755
            archive.addfile(member)
            return
        with paths.reading(folder, item.parts[-1]) as (content, info):
            member.size = info.st_size
            member.mode = info.st_mode & 0o777
            member.mtime = int(info.st_mtime)
            archive.addfile(member, content)


def _send(ctx: contract.Context, sandbox: str, upload: _Upload) -> None:
    """Unpack under a temporary name, then give every file its name."""
    destination = str(upload.destination)
    stage = f".cabin1-copy-{contract.new_id()}"
    count = str(len(upload.items))
    with tempfile.TemporaryFile() as data:
        with tarfile.open(fileobj=data, mode="w") as archive, upload.root() as top:
            for item in upload.items:
                with _host(upload.shown.joinpath(*item.parts), upload.refuse):
                    _add(archive, top, item)
        data.seek(0)
        _step(ctx, "copy")
        unpack = ["python3", "-I", "-c", _UNPACK, destination, stage, count]
        _run(ctx, sandbox, unpack, stdin=data)
    _step(ctx, "rename")
    _run(ctx, sandbox, ["python3", "-I", "-c", _MOVE, destination, stage])


def send_files(
    ctx: contract.Context,
    sandbox: str,
    root: Path,
    names: Sequence[str],
    destination: PurePosixPath,
) -> None:
    """Copy the named files below ``root`` into a folder of the sandbox."""
    safe = [paths.safe_relative(name) for name in names]
    opener = functools.partial(paths.folder_at, root)
    items = []
    with _host(root, _invalid, kind="folder"):
        with opener() as top:
            for name in safe:
                with _host(root / name, _invalid):
                    items.append(_describe(top, name.parts, str(name)))
    upload = _upload(opener, root, _invalid, items, destination)
    for name in safe:
        paths.check_local(Path(name), root)
    _send(ctx, sandbox, upload)


def _plan_upload(project: str, text: str, to: str) -> tuple[_Upload, str]:
    """Plan ``cp --in``: a folder's content, or one file under its new name.

    Returns also where in the project the copy will be.
    """
    parts = paths.staged_parts(text, project)
    destination = paths.safe_relative(to)
    folder, refuse, hint = _staged(project)
    shown = folder.joinpath(*parts)
    root = functools.partial(_in_staging, project, ())
    with root() as top, _host(shown, refuse, hint):
        first = _describe(top, parts, destination.name)
        if first.kind == "dir":
            items = _tree(top, parts)
            landed = destination
        elif first.kind == "symlink":
            raise refuse(f"{shown} is a symbolic link")
        else:
            name = destination.name
            if to.endswith("/") or not name:
                name = parts[-1]
            else:
                destination = destination.parent
            items = [replace(first, name=name)]
            landed = destination / name
    return _upload(root, folder, refuse, items, destination), str(landed)


# --- Out of the sandbox -----------------------------------------------------


@dataclass(frozen=True)
class _Target:
    """Where an export goes: a name in an open folder of the host."""

    folder: int
    name: str  # "" for the folder itself
    path: Path  # for messages and the result
    refuse: _Refuse


def _source(text: str) -> PurePosixPath:
    """Check the path of an export; it is held to the rules of publishing."""
    source = paths.safe_relative(text)
    found = paths.problems([paths.Entry(str(source), "dir")])
    if found:
        _unsafe(found)
    return source


def _outside_state(destination: Path) -> Path:
    """Check a host path of an export and return it without linked folders.

    The state folder of cabin1 is never a target: what a sandbox sends must not
    become a record, a configuration or an approval. ``cp`` has its own rule,
    the staging folder; this one is for the other callers of ``receive_files``.
    """
    paths.check_local(destination)
    full = Path(os.path.realpath(destination))
    root = contract.state_root()
    if root.exists():
        for folder in (full, *full.parents):
            if folder.exists() and os.path.samefile(folder, root):
                raise paths.refusal("cp does not write into the cabin1 state folder.")
    return full


@contextlib.contextmanager
def _anywhere(full: Path) -> Iterator[_Target]:
    """Open the folder of a destination that ``_outside_state`` passed."""
    with _host(full.parent, _invalid, kind="folder"):
        number = os.open(full.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield _Target(number, full.name, full, _invalid)
    finally:
        os.close(number)


@contextlib.contextmanager
def _staged_target(project: str, parts: tuple[str, ...]) -> Iterator[_Target]:
    """Open the folder of a destination in the staging folder."""
    folder, refuse, _ = _staged(project)
    with _in_staging(project, parts[:-1]) as number:
        name = parts[-1] if parts else ""
        yield _Target(number, name, folder.joinpath(*parts), refuse)


def _existing(
    folder: int, name: str, shown: Path, refuse: _Refuse
) -> os.stat_result | None:
    """Look at what has the name of a target; refuse what is not written over."""
    with _host(shown, refuse):
        found = paths.lstat(folder, name)
    if found is None or stat.S_ISDIR(found.st_mode):
        return found
    if stat.S_ISLNK(found.st_mode):
        raise refuse(f"{shown} is a symbolic link")
    if not stat.S_ISREG(found.st_mode):
        raise refuse(f"{shown} is not a file or folder")
    if found.st_nlink > 1:
        raise refuse(f"{shown} is a hardlink: the file has more than one name")
    return found


@contextlib.contextmanager
def _inside(target: _Target) -> Iterator[int]:
    """Open the folder that a target names."""
    with _host(target.path, target.refuse, kind="folder"):
        parts = [target.name] if target.name else []
        with paths.opened(target.folder, parts) as found:
            number = os.dup(found)
    try:
        yield number
    finally:
        os.close(number)


def _check_export(project: str, parts: tuple[str, ...], source: PurePosixPath) -> None:
    """Refuse a destination of ``cp`` before anything is started."""
    with _staged_target(project, parts) as target:
        if not target.name:
            return
        found = _existing(target.folder, target.name, target.path, target.refuse)
        if found is None or not stat.S_ISDIR(found.st_mode) or not source.name:
            return
        with _inside(target) as inner:
            shown = target.path / source.name
            _existing(inner, source.name, shown, target.refuse)


def _number(odd: _Odd, text: bytes) -> int:
    """Read a size of a pax record: digits only, however tarfile would read it."""
    if text[:1] == b"-" and text[1:].isdigit():
        raise odd("a file of negative size")
    if not text.isdigit() or len(text) > 18:
        raise odd("a size that is not a number")
    return int(text)


def _records(odd: _Odd, body: bytes) -> dict[bytes, bytes]:
    """Read a pax header: records "length key=value\\n" and nothing else."""
    records: dict[bytes, bytes] = {}
    start = 0
    while start < len(body):
        space = body.find(b" ", start, start + 8)
        digits = body[start:space] if space > start else b""
        stop = start + int(digits) if digits.isdigit() else 0
        key, equals, value = body[space + 1 : stop - 1].partition(b"=")
        ended = space + 1 < stop <= len(body) and body[stop - 1 : stop] == b"\n"
        if not (ended and key and equals) or key in records:
            raise odd("a damaged pax header")
        records[key] = value
        start = stop
    return records


def _check_map(odd: _Odd, text: bytes, size: int, stored: int) -> None:
    """A sparse map: pieces in order, within the file and the stored bytes."""
    numbers = [_number(odd, number) for number in text.split(b",")]
    end = used = 0
    for start, length in zip(numbers[::2], numbers[1::2]):
        if start < end or start + length > size:
            raise odd("a damaged sparse file")
        end = start + length
        used += length
    if len(numbers) % 2 or used > stored:
        raise odd("a damaged sparse file")


def _stored(odd: _Odd, info: tarfile.TarInfo, records: dict[bytes, bytes]) -> int:
    """Return the bytes of content that follow a member header; check them."""
    stored = _number(odd, records[b"size"]) if b"size" in records else info.size
    sparse = {key for key in records if key.startswith(b"GNU.sparse.")}
    if sparse:
        keys = (b"GNU.sparse.size", b"GNU.sparse.realsize")
        sizes = {_number(odd, records[key]) for key in keys if key in records}
        plain = info.isreg() and b"size" not in records and sparse <= _SPARSE
        if not plain or b"GNU.sparse.map" not in records or len(sizes) > 1:
            raise odd("an unusual sparse file")
        size = sizes.pop() if sizes else stored
        _check_map(odd, records[b"GNU.sparse.map"], size, stored)
    # tarfile skips content only after a file or a type that it does not know.
    if stored and not info.isreg() and info.type in tarfile.SUPPORTED_TYPES:
        raise odd("content for what is not a file")
    return stored


def _blocks(size: int) -> int:
    """Return the bytes that a content of ``size`` takes in an archive."""
    return (size + tarfile.BLOCKSIZE - 1) // tarfile.BLOCKSIZE * tarfile.BLOCKSIZE


def _header(odd: _Odd, block: bytes) -> tarfile.TarInfo:
    """Read one header block, with the parser that ``tarfile`` uses for it."""
    try:
        info = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
    except (tarfile.HeaderError, ValueError) as error:
        raise odd("something that is not an archive") from error
    if info.size < 0:
        raise odd("a file of negative size")
    if info.type == tarfile.XGLTYPE:  # tarfile copies it into every member
        raise odd("a pax global header")
    if info.type == tarfile.GNUTYPE_SPARSE:
        raise odd("a sparse file of the old format")
    return info


def _scan(sandbox: str, data: BinaryIO, most: int) -> None:
    """Walk the headers of an export before ``tarfile`` reads any of them.

    Refuse what makes it run on, hold more than the archive or recurse, and
    more than ``most`` entries below the top. Reading stops at the first.
    """
    odd: _Odd = functools.partial(_unreadable, sandbox)
    end = data.seek(0, os.SEEK_END)
    data.seek(0)
    members = 0
    extended: set[str] = set()  # the headers that wait for their member
    records: dict[bytes, bytes] = {}
    while True:
        block = data.read(tarfile.BLOCKSIZE)
        if len(block) < tarfile.BLOCKSIZE:
            raise odd("a cut-off archive")
        if block.count(0) == len(block):  # the end of the archive
            if extended:
                raise odd("a header that describes nothing")
            return
        info = _header(odd, block)
        slot = _EXTENDED.get(info.type)
        if slot:
            if slot in extended:
                raise odd("a repeated extended header")
            if info.size > _HEADER_MAX:
                raise odd("an oversized extended header")
            extended.add(slot)
            body = data.read(_blocks(info.size))
            if len(body) < _blocks(info.size):
                raise odd("a cut-off archive")
            if slot == "pax":
                if any(body[info.size :]):
                    raise odd("a damaged pax header")
                records = _records(odd, body[: info.size])
            continue
        members += 1
        if members > most + 1:  # the top is one of them
            raise _over(sandbox, "the export has", "copy_out_max_entries", most)
        skip = _blocks(_stored(odd, info, records))
        if skip > end - data.tell():
            raise odd("a cut-off archive")
        data.seek(skip, os.SEEK_CUR)
        extended, records = set(), {}


@contextlib.contextmanager
def _archive(
    data: BinaryIO,
) -> Iterator[tuple[tarfile.TarFile, Iterator[tarfile.TarInfo]]]:
    """Open a scanned export; its members are read one at a time and not kept."""
    data.seek(0)
    with tarfile.open(fileobj=data, mode="r:") as archive:

        def members() -> Iterator[tarfile.TarInfo]:
            while (info := archive.next()) is not None:
                cast(Any, archive).members.clear()  # not in the type stubs
                yield info

        yield archive, members()


def _kind(info: tarfile.TarInfo) -> str:
    for kind, test in (
        ("file", info.isreg),
        ("dir", info.isdir),
        ("symlink", info.issym),
        ("hardlink", info.islnk),
    ):
        if test():
            return kind
    return "other"


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _write_file(
    archive: tarfile.TarFile,
    info: tarfile.TarInfo,
    folder: int,
    name: str,
    sandbox: str,
) -> None:
    """Write one file of the archive under a new name; no special mode bits."""
    content = archive.extractfile(info)
    if content is None:
        raise _unreadable(sandbox, "a file without content")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with content, open(os.open(name, flags, 0o600, dir_fd=folder), "wb") as target:
        shutil.copyfileobj(content, target)
        if target.tell() != info.size:
            raise _unreadable(sandbox, "a cut-off archive")
        os.fchmod(target.fileno(), 0o755 if info.mode & 0o100 else 0o644)


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _put_file(
    archive: tarfile.TarFile,
    info: tarfile.TarInfo,
    folder: int,
    name: str,
    sandbox: str,
) -> None:
    """Write beside the target, then rename over it.

    The rename replaces the name: a link put there is not written through.
    """
    draft = f".cabin1-{contract.new_id()}.tmp"  # no longer than a name may be
    try:
        _write_file(archive, info, folder, draft, sandbox)
        os.replace(draft, name, src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(draft, dir_fd=folder)


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _put_folder(
    archive: tarfile.TarFile,
    members: Iterator[tarfile.TarInfo],  # those below the top
    folder: int,
    name: str,
    sandbox: str,
) -> list[str]:
    """Build the folder under a temporary name, then rename it."""
    stage = f".cabin1-{contract.new_id()}.tmp"
    files: list[str] = []
    links: list[tuple[tuple[str, ...], str]] = []
    os.mkdir(stage, dir_fd=folder)
    try:
        with paths.opened(folder, [stage]) as top:
            for info in members:
                parts = PurePosixPath(info.name).parts
                if info.isdir():
                    with paths.opened(top, parts, create=True):
                        continue
                files.append("/".join(parts))
                if info.issym():
                    links.append((parts, info.linkname))
                    continue
                with paths.opened(top, parts[:-1], create=True) as inner:
                    _write_file(archive, info, inner, parts[-1], sandbox)
            # Links come last, so that nothing is written through one.
            for parts, linkname in links:
                with paths.opened(top, parts[:-1], create=True) as inner:
                    os.symlink(linkname, parts[-1], dir_fd=inner)
        # Over an empty folder, or as a new one.
        os.rename(stage, name, src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        shutil.rmtree(stage, ignore_errors=True, dir_fd=folder)
    return sorted(files)


def _check_folder_target(target: _Target) -> None:
    """What the sandbox sends is never mixed with what the host has."""
    if not target.name:
        raise _taken(f"{target.path} stays; copy a folder to a new folder in it.")
    found = _existing(target.folder, target.name, target.path, target.refuse)
    if found is None:
        return
    if stat.S_ISDIR(found.st_mode):
        with _inside(target) as inner:
            if not os.listdir(inner):
                return
    raise _taken(f"{target.path} exists; copy a folder to a new or empty one.")


def _export_file(
    archive: tarfile.TarFile,
    top: tarfile.TarInfo,
    target: _Target,
    source_name: str,
    sandbox: str,
) -> tuple[list[str], Path]:
    """Copy a file to the name of the target, or into it if it is a folder."""
    if target.name:
        found = _existing(target.folder, target.name, target.path, target.refuse)
        if found is None or not stat.S_ISDIR(found.st_mode):
            _put_file(archive, top, target.folder, target.name, sandbox)
            return [target.name], target.path
    with _inside(target) as inner:
        path = target.path / source_name
        found = _existing(inner, source_name, path, target.refuse)
        if found is not None and stat.S_ISDIR(found.st_mode):
            raise _taken(f"{path} is a folder.")
        _put_file(archive, top, inner, source_name, sandbox)
    return [source_name], path


def _check_reach(sandbox: str, info: tarfile.TarInfo, limits: contract.Limits) -> None:
    """Refuse a path that is too deep, or a path or link target too long."""
    parts = PurePosixPath(info.name).parts
    if len(parts) > limits.copy_out_max_depth:
        name = "copy_out_max_depth"
        raise _over(sandbox, "a path is deeper by", name, limits.copy_out_max_depth)
    longest = limits.copy_out_max_path_bytes
    for text in ("/".join(parts), info.linkname):
        if len(text.encode("utf-8", "surrogateescape")) > longest:
            name = "copy_out_max_path_bytes"
            raise _over(sandbox, "a path or link target takes", name, longest)


def _check_export_archive(
    sandbox: str, source: PurePosixPath, data: BinaryIO, limits: contract.Limits
) -> bool:
    """Check the whole archive before anything is written; True for a file."""
    most = limits.copy_out_max_entries
    _scan(sandbox, data, most)
    entries: list[paths.Entry] = []
    total = 0
    with _archive(data) as (_, members):
        top = next(members, None)
        if top is None or top.name != ".":
            raise _unreadable(sandbox, "an unexpected archive")
        if not (top.isreg() or top.isdir()):
            _unsafe([paths.Problem(str(source), "the source is a link or special")])
        total += top.size if top.isreg() else 0
        for info in members:
            if top.isreg():
                raise _unreadable(sandbox, "an unexpected archive")
            _check_reach(sandbox, info, limits)
            entries.append(paths.Entry(info.name, _kind(info), info.linkname))
            total += info.size if info.isreg() else 0
    # A path creates its folders, also those that are not listed.
    if paths.tree_size((entry.path for entry in entries), most) > most:
        raise _over(sandbox, "the export has", "copy_out_max_entries", most)
    found = paths.problems(entries)
    if found:
        _unsafe(found)
    # A sparse file declares its full size, which is what gets written.
    if total > limits.copy_out_max_bytes:
        what = "the unpacked files are together"
        raise _over(sandbox, what, "copy_out_max_bytes", limits.copy_out_max_bytes)
    return top.isreg()


def _not_stored(sandbox: str, target: _Target, error: OSError) -> contract.CabinError:
    """The error for an export that the host could not store."""
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"Nothing was written: not enough disk space for {target.path}.",
            next=contract.ASK_OWNER,
        )
    if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return target.refuse(f"{target.path} cannot be used: {error.strerror}")
    return _unreadable(sandbox, f"a file that the host cannot store ({error.strerror})")


def _write_export(
    sandbox: str,
    source: PurePosixPath,
    data: BinaryIO,
    target: _Target,
    limits: contract.Limits,
) -> tuple[list[str], Path]:
    """Check the whole archive, then write it; return the files and the path.

    A file gets its name only when complete, and a folder only as a whole, so
    every error leaves the host as it was.
    """
    try:
        is_file = _check_export_archive(sandbox, source, data, limits)
        with _archive(data) as (archive, members):
            top = next(members)
            if is_file:
                return _export_file(archive, top, target, source.name, sandbox)
            _check_folder_target(target)
            files = _put_folder(archive, members, target.folder, target.name, sandbox)
            return files, target.path
    except (tarfile.TarError, ValueError, EOFError, RecursionError) as error:
        raise _unreadable(sandbox, "something that is not an archive") from error
    except OSError as error:
        raise _not_stored(sandbox, target, error) from error


def _receive(
    ctx: contract.Context,
    sandbox: str,
    source: PurePosixPath,
    place: Callable[[], contextlib.AbstractContextManager[_Target]],
) -> tuple[list[str], Path]:
    """Fetch from the sandbox, then open the destination and write it."""
    limits = state.load_limits()
    limit = limits.copy_out_max_bytes
    before = ctx.changed
    fetched = False
    try:
        with tempfile.TemporaryFile() as data:
            _step(ctx, "copy")
            pack = ["python3", "-I", "-c", _PACK, str(source)]
            capped = cast(BinaryIO, sbx.Capped(data, limit))
            missing = f"There is no {source}."
            try:
                _run(ctx, sandbox, pack, stdout=capped, missing=missing)
            except sbx.TooMuch as error:
                ctx.changed = before  # the sandbox was only read
                what = "the transfer from the sandbox is"
                raise _over(sandbox, what, "copy_out_max_bytes", limit) from error
            fetched = True
            _step(ctx, "rename")
            with place() as target:
                return _write_export(sandbox, source, data, target, limits)
    except contract.CabinError:
        if fetched:  # the sandbox was only read, the host not written
            ctx.changed = before
        raise


def receive_files(
    ctx: contract.Context, sandbox: str, source: PurePosixPath, destination: Path
) -> list[str]:
    """Copy out with the path and link checks; return the file names.

    A file is copied to the name ``destination``, or into it if it is a folder.
    The content of a folder is copied into ``destination``, which must be new or
    empty.
    """
    source = _source(str(source))
    place = functools.partial(_anywhere, _outside_state(destination))
    return _receive(ctx, sandbox, source, place)[0]


# --- The command ------------------------------------------------------------


def _one_direction(args: Mapping[str, Any]) -> str | None:
    if (args["in"] is None) == (args["out"] is None):
        return "Give either --in or --out."
    return None


def _cp(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    sandbox = contract.sandbox_name(project)
    to: str = ctx.args["to"]
    upload = None
    landed = ""
    source = PurePosixPath()
    parts: tuple[str, ...] = ()
    # Every path is checked before anything is done.
    if ctx.args["in"] is not None:
        upload, landed = _plan_upload(project, ctx.args["in"], to)
    else:
        source = _source(ctx.args["out"])
        parts = paths.staged_parts(to, project)
        _check_export(project, parts, source)
    with execute.then_recovery_point(ctx, project) as changing:
        with execute.project_work(ctx, project):
            with execute.marked(ctx, project):
                way = "out" if upload is None else "in"
                detail: dict[str, Any] = {"direction": way}
                with execute.audited(ctx, project, detail):
                    if upload is not None:
                        changing()
                        _send(ctx, sandbox, upload)
                        files = upload.files
                    else:
                        place = functools.partial(_staged_target, project, parts)
                        files, path = _receive(ctx, sandbox, source, place)
                        landed = str(path)
                    detail["files"] = len(files)
        return {
            "files": files,
            "path": landed,  # in the project for --in, on the host for --out
            "staging": str(contract.paths().staging(project)),
            "cleanup_pending": execute.pending_stop(project) is not None,
        }


COMMANDS = (
    contract.Command(
        name="cp",
        handler=_cp,
        lock=contract.Lock.SHARED,
        steps=("marker", "copy", "rename"),
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--in"),
            contract.Option("--out"),
            contract.Option("--to", required=True),
        ),
        example=("--project", "t-1", "--in", "in.txt", "--to", "in.txt"),
        needs_project=True,
        uses_sandbox=True,
        check=_one_direction,
    ),
)
