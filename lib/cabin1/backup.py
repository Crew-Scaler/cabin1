"""``cabin1 backup``, ``backup prune``, recovery points and retention (unit D3,
design sections 10 and 11).

The functions that other units call need the project to be held exclusively
(``operations.using`` with an exclusive lock, which has stopped the sandbox). The
project folder in a sandbox is the working directory of ``sbx exec``, as for
``cp``.

A backup whose ID an unfinished operation record notes
(``operation.note(backup=ID)``) is never removed. ``create`` applies retention,
so note the ID of a backup that is needed before calling it.

The file of a backup is a tar archive that is never unpacked on the host:
``cabin1/seed.json``, written by the host (the seed manifest, or null), then what
the sandbox sends, the project under ``files`` and ``cabin1/skipped.json``. So
links and names are kept as they are in the project. It is written as ``ID.part``
and gets its name only when it is complete and checked. Whoever holds the project
alone may remove an ``ID.part``: nobody else can be writing it.
"""

# Declarations of different units look alike on purpose. One file on purpose:
# unit D3 owns this module only, and it holds the scripts that run in a sandbox.
# pylint: disable=duplicate-code,too-many-lines
from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import tarfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, cast

import cabin1.create as sandboxes

from cabin1 import (
    contract,
    copy,
    defaults,
    execute,
    jobs,
    locks,
    manifest,
    operations,
    presence,
    recovery,
    sbx,
    state,
    worker,
)

# Retention (D-6): how many agent and how many automatic backups are kept.
KEEP = 5
# A recovery point is made if the newest backup is older than this (D-15).
RECOVERY_AGE_S = 3600
ORIGINS = ("agent", "automatic", "seed", "published")
# The origins with a limit of their own; of the others the newest is kept.
_LIMITED = ("agent", "automatic")
_TASK = "backup"
# Exit statuses of the scripts that run in the sandbox.
_CHANGED = 45  # a file changed while it was read
_NOT_EMPTY = 46  # the project folder to restore into has something in it
# The members of the archive.
_SEED = "cabin1/seed.json"
_SKIPPED = "cabin1/skipped.json"
_FILES = "files"
_SKIPPED_MOST = 16 * 1024**2
# How much of the list of skipped paths, which the sandbox writes, is kept.
_SKIPPED_KEPT = 1000
_SKIPPED_NAME = 1024  # characters
_GIB = 1024**3
_BLOCK = 1024**2
_TIME = "%Y-%m-%dT%H:%M:%SZ"
# What a record needs so that it can be used.
_FIELDS: dict[str, type] = {
    "id": str,
    "project": str,
    "sandbox_id": str,
    "created_at": str,
    "origin": str,
    "size": int,
    "sha256": str,
    "skipped": list,
    "settings": dict,
}

# Both scripts run with the Python of the sandbox image, isolated (-I).
# Arguments: "pack" or "digest", then the names of the excluded folders. The
# input lists the tracked paths that are in such folders. "pack" writes the
# archive; "digest" writes only a sum over names, permissions, content and link
# targets of the same entries.
_PACK = f"""
import hashlib, io, json, os, stat, sys, tarfile

excluded = set(sys.argv[2:])
tracked = set(json.loads(sys.stdin.buffer.read() or b"[]"))
above = set()
for path in tracked:
    parts = path.split("/")
    above.update("/".join(parts[:end]) for end in range(1, len(parts)))
skipped = []


def walk(folder, hidden):
    for name in sorted(os.listdir(folder or ".")):
        path = folder + "/" + name if folder else name
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            inside = hidden or name in excluded
            if inside and not hidden:
                skipped.append(path + "/")
            if inside and path not in above:
                continue
            yield path, info
            yield from walk(path, inside)
        elif hidden and path not in tracked:
            continue
        elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            yield path, info
        else:
            skipped.append(path)


def digest():
    lines = []
    for path, info in walk("", False):
        bits = info.st_mode & 0o777
        if stat.S_ISDIR(info.st_mode):
            lines.append(["d", path, bits])
        elif stat.S_ISLNK(info.st_mode):
            lines.append(["l", path, os.readlink(path)])
        else:
            content = hashlib.sha256()
            with open(path, "rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    content.update(block)
            lines.append(["f", path, bits, content.hexdigest()])
    print(hashlib.sha256(json.dumps(sorted(lines)).encode()).hexdigest())


def pack():
    changed = False
    out = sys.stdout.buffer
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as archive:

        def member(path, name):
            info = archive.gettarinfo(path, name)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = int(info.mtime)
            return info

        archive.addfile(member(".", "{_FILES}"))
        for path, before in walk("", False):
            try:
                info = member(path, "{_FILES}/" + path)
                if not info.isreg():
                    archive.addfile(info)
                    continue
                with open(path, "rb") as handle:
                    try:
                        archive.addfile(info, handle)
                    except OSError:
                        if os.fstat(handle.fileno()).st_size >= info.size:
                            raise
                        sys.exit({_CHANGED})
                    after = os.fstat(handle.fileno())
                was = (before.st_size, before.st_mtime_ns)
                changed = changed or (after.st_size, after.st_mtime_ns) != was
            except FileNotFoundError:
                changed = True
        text = json.dumps(sorted(skipped)).encode()
        end = tarfile.TarInfo("{_SKIPPED}")
        end.size = len(text)
        archive.addfile(end, io.BytesIO(text))
    if changed:
        sys.exit({_CHANGED})


pack() if sys.argv[1] == "pack" else digest()
"""
# Argument: a new ID; the input is the file of a backup. The files are unpacked
# beside the project folder, which then gets their folder in one rename.
_RESTORE = f"""
import glob, os, shutil, sys, tarfile

project = os.getcwd()
beside = os.path.dirname(project)
for old in glob.glob(os.path.join(glob.escape(beside), ".cabin1-restore-*")):
    shutil.rmtree(old, ignore_errors=True)
if os.listdir(project):
    sys.exit({_NOT_EMPTY})
stage = os.path.join(beside, ".cabin1-restore-" + sys.argv[1])
os.mkdir(stage)
found = {{}}


def packed(archive):
    for member in archive:
        head, _, name = member.name.partition("/")
        if member.name == "{_SKIPPED}":
            found["end"] = True
        elif member.name == "{_FILES}":
            found["mode"] = member.mode
        elif head == "{_FILES}":
            member.name = name
            if member.islnk():
                member.linkname = member.linkname.partition("/")[2]
            yield member


def as_packed(member, path):
    return tarfile.tar_filter(member, path).replace(mode=member.mode & 0o777)


try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        archive.extractall(stage, members=packed(archive), filter=as_packed)
    if "end" not in found:
        sys.exit("The backup did not arrive completely.")
    os.chmod(stage, found["mode"] & 0o777)
    os.rename(stage, project)
finally:
    shutil.rmtree(stage, ignore_errors=True)
"""


# --- Records -----------------------------------------------------------------


def _folder(project: str) -> Path:
    return contract.paths().project(project) / "backups"


def _order(record: contract.BackupRecord) -> tuple[str, str]:
    """Sort by time; IDs decide between those of one second."""
    return record["created_at"], record["id"]


def _valid(value: dict[str, Any], project: str, item: str) -> bool:
    return (
        all(isinstance(value.get(name), kind) for name, kind in _FIELDS.items())
        # None is a value of the seed, so it must be there.
        and isinstance(value.get("seed", ""), (dict, type(None)))
        and value["id"] == item
        and value["project"] == project
        and value["origin"] in ORIGINS
    )


def find(
    project: str, item: object, warnings: list[str]
) -> contract.BackupRecord | None:
    """Return the backup of this ID, if it has a valid record and a file.

    No checksum is compared. ``item`` may come from a record or the caller. A
    record that is not valid gives a warning; one that cannot be read raises
    ``state.Damaged``.
    """
    if not isinstance(item, str) or not contract.valid_id(item):
        return None
    value = state.read_record(contract.paths().backup_record(project, item), warnings)
    if value is None:
        return None
    if not _valid(value, project, item):
        warnings.append(f"The record of backup {item} of {project} is not valid.")
        return None
    if not contract.paths().backup(project, item).is_file():
        return None
    return cast(contract.BackupRecord, value)


def _records(project: str, warnings: list[str]) -> list[contract.BackupRecord]:
    """Return the backups that have a valid record and a file, oldest first."""
    found = []
    for path in _folder(project).glob("*.json"):
        try:
            record = find(project, path.stem, warnings)
        except state.Damaged as error:
            warnings.append(error.message)
            continue
        if record is not None:
            found.append(record)
    return sorted(found, key=_order)


def latest(project: str, warnings: list[str]) -> contract.BackupRecord | None:
    """Return the newest backup that has a record and a file; checks no sum."""
    found = _records(project, warnings)
    return found[-1] if found else None


def age_s(created_at: str) -> int | None:
    """Return the seconds since the time of a record; None if it is not one."""
    try:
        made = datetime.strptime(created_at, _TIME).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0, int(contract.clock().now() - made.timestamp()))


def _sum(path: Path) -> tuple[int, str]:
    """Return size and checksum of a file."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(_BLOCK), b""):
            digest.update(block)
            size += len(block)
    return size, digest.hexdigest()


def _intact(project: str, record: contract.BackupRecord) -> bool:
    try:
        found = _sum(contract.paths().backup(project, record["id"]))
    except OSError:
        return False
    return found == (record["size"], record["sha256"])


def check(project: str, record: contract.BackupRecord) -> None:
    """Raise if the file fails its checksum, naming the previous good backup."""
    if _intact(project, record):
        return
    older = [r for r in _records(project, []) if _order(r) < _order(record)]
    good = next((r["id"] for r in reversed(older) if _intact(project, r)), None)
    other = f"the previous good backup is {good}" if good else "no earlier one is good"
    raise contract.CabinError(
        contract.Exit.REFUSED,
        f"Backup {record['id']} of project {project} fails its checksum; {other}.",
        next=contract.ASK_OWNER,
        data={"backup": record["id"], "previous_good": good},
    )


# --- In the sandbox ----------------------------------------------------------


@contextlib.contextmanager
def _sandbox(ctx: contract.Context, project: str) -> Iterator[None]:
    """Have the project sandbox checked, placed and running.

    A blocked sandbox is refused before it is started (design 10).
    """
    name = contract.sandbox_name(project)
    limits = state.load_limits()
    client = sbx.Sbx(limits)

    def running() -> list[str]:
        return [box.name for box in client.ls() if box.status != "stopped"]

    wait = ctx.args.get("wait")
    wait_s = limits.lock_wait_s if wait is None else wait
    was_running = recovery.is_running(project)
    defaults.require_ready(ctx, project)
    with locks.places([name], limits.max_running, running, wait_s):
        recovery.start_checked(ctx, project, was_running)
        yield


def seed_manifest(ctx: contract.Context, project: str) -> manifest.Manifest | None:
    """Return the seed manifest of a project; rebuild a lost one (design 10).

    None for a project without a recorded seed and without a manifest. If that
    of a seeded project cannot be rebuilt, this raises: the tracked files in
    excluded folders are unknown then, and a backup would leave them out.
    """
    record = state.load_project(project, ctx.warnings)
    if record is None or record["seed"] is None:
        return manifest.load(project, ctx.warnings)
    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from cabin1 import seed  # it makes its backup with this module

    try:
        return seed.load_manifest(ctx, project)
    except contract.CabinError as error:
        if error.code is contract.Exit.PREREQUISITE:  # a file of a newer cabin1
            raise
        raise contract.CabinError(
            contract.Exit.REFUSED,
            f"The seed manifest of project {project} is lost and cannot be rebuilt, "
            f"so no backup is made: {error.message}",
            next=contract.ASK_OWNER,
        ) from error


def _tracked(found: manifest.Manifest | None) -> list[str]:
    """Return the tracked paths that are in excluded folders."""
    if found is None:
        return []
    names = manifest.excluded_names()
    return [i.path for i in found.items if manifest.is_excluded(i.path, names)]


def _walk(
    ctx: contract.Context,
    project: str,
    mode: str,
    tracked: list[str],
    stdout: BinaryIO | None = None,
) -> sbx.Completed:
    """Run the script that reads the project."""
    given = io.BytesIO(json.dumps(tracked).encode()) if tracked else None
    argv = ["python3", "-I", "-X", "utf8", "-c", _PACK, mode]
    return execute.run_inside(
        ctx,
        contract.sandbox_name(project),
        argv + list(manifest.excluded_names()),
        state.load_limits().job_timeout_s,
        given,
        stdout,
    )


def _require_success(done: sbx.Completed, project: str) -> None:
    look = execute.look(project)
    execute.require_success(done, look, look)


def _step(ctx: contract.Context, name: str) -> None:
    """Mark a step of ``backup``; another command has steps of its own."""
    if ctx.command.label == "backup":
        ctx.step(name)


# --- Making a backup ---------------------------------------------------------


def _unknown(project: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.NOT_FOUND,
        f"There is no project {project}.",
        next="cabin1 status --json",
    )


def _max_bytes(record: contract.ProjectRecord) -> int:
    """Return the limit of a backup: the size of the disk of its sandbox.

    What the sandbox sends is not trusted to end; a sparse file can be read as
    far more than the disk holds.
    """
    return record["disk_gib"] * _GIB


def _seed_member(found: manifest.Manifest | None) -> bytes:
    """Return the first member of the archive, without an end of archive."""
    value = None if found is None else manifest.as_record(found)
    text = json.dumps(value).encode()
    info = tarfile.TarInfo(_SEED)
    info.size = len(text)
    info.mode = 0o600
    padding = bytes(-len(text) % tarfile.BLOCKSIZE)
    return info.tobuf(tarfile.PAX_FORMAT) + text + padding


def _odd(project: str, why: str) -> contract.CabinError:
    """The error for an archive that is not what was asked for."""
    name = contract.sandbox_name(project)
    return copy._unreadable(name, why)  # pylint: disable=protected-access


def _placed(tree: dict[str, Any], parts: list[str], folder: bool) -> int | None:
    """Note a member; return how many entries unpacking it adds.

    ``tree`` holds a dict for each folder and None for anything else. None is
    returned for a member that cannot be unpacked beside the earlier ones:
    nothing is below what is not a folder, and only a folder is listed again.
    """
    added = 0
    for part in parts[:-1]:
        if part not in tree:
            tree[part] = {}
            added += 1
        tree = tree[part]
        if tree is None:
            return None
    if parts[-1] not in tree:
        tree[parts[-1]] = {} if folder else None
        return added + 1
    return added if folder and tree[parts[-1]] is not None else None


def _check_member(
    project: str, info: tarfile.TarInfo, files: set[str], tree: dict[str, Any]
) -> int:
    """Accept files, folders and links below ``files``; return what they add."""
    parts = info.name.split("/")
    inside = len(parts) > 1 and parts[0] == _FILES
    if not inside or any(part in ("", ".", "..") for part in parts):
        raise _odd(project, "an archive with a path outside the project")
    if info.isreg() or (info.islnk() and info.linkname in files):
        files.add(info.name)
    elif not (info.isdir() or info.issym()):
        raise _odd(project, "an archive with an unusual entry")
    added = _placed(tree, parts[1:], info.isdir())
    if added is None:
        raise _odd(project, "an archive that cannot be unpacked")
    return added


def _skipped_names(
    project: str, archive: tarfile.TarFile, info: tarfile.TarInfo
) -> list[str]:
    content = archive.extractfile(info) if info.size <= _SKIPPED_MOST else None
    value = json.loads(content.read()) if content else None
    if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
        raise _odd(project, "an archive with an unusual list")
    return value


def _capped(ctx: contract.Context, names: list[str], tracked: list[str]) -> list[str]:
    """Return the list of skipped paths with a bound on its size.

    Folders that hold tracked files are kept first, as ``rm`` warns about them.
    """
    holding = {
        path[: at + 1]
        for path in tracked
        for at, letter in enumerate(path)
        if letter == "/"
    }
    fit = [n for n in names if len(n) <= _SKIPPED_NAME or n in holding]
    fit.sort(key=lambda name: name not in holding)
    kept = sorted(fit[:_SKIPPED_KEPT])
    if len(kept) < len(names):
        ctx.warn(
            f"The sandbox listed {len(names)} skipped paths; {len(kept)} of them "
            "are kept."
        )
    return kept


def _verify(project: str, data: BinaryIO) -> list[str]:
    """Read a new archive back; return what the sandbox left out."""
    most = state.load_limits().copy_out_max_entries
    # Beside the entries of the project: the seed, the top and the list.
    # pylint: disable-next=protected-access  # safe headers before tarfile reads
    copy._scan(contract.sandbox_name(project), data, most + 2)
    files: set[str] = set()
    tree: dict[str, Any] = {}
    entries = 0  # with the folders that paths create without listing them
    skipped: list[str] | None = None
    try:
        # pylint: disable-next=protected-access  # keeps no members in memory
        with copy._archive(data) as (archive, members):
            seed, top = next(members, None), next(members, None)
            if not seed or not top or (seed.name, top.name) != (_SEED, _FILES):
                raise _odd(project, "an unexpected archive")
            if not top.isdir():
                raise _odd(project, "an unexpected archive")
            for info in members:
                if skipped is not None:
                    raise _odd(project, "an archive that goes on after its end")
                # It declares any size, which is hashed later; none is packed.
                if info.issparse():
                    raise _odd(project, "an archive with a sparse file")
                if info.name == _SKIPPED and info.isreg():
                    skipped = _skipped_names(project, archive, info)
                else:
                    entries += _check_member(project, info, files, tree)
                    if entries > most:
                        name = contract.sandbox_name(project)
                        # pylint: disable-next=protected-access  # as for exports
                        raise copy._over(
                            name, "the backup has", "copy_out_max_entries", most
                        )
    except (tarfile.TarError, ValueError, EOFError, RecursionError) as error:
        raise _odd(project, "something that is not an archive") from error
    if skipped is None:
        raise _odd(project, "an incomplete archive")
    return skipped


def _restart(ctx: contract.Context, project: str) -> None:
    """Stop the sandbox, which ends what changes files, and start it again."""
    name = contract.sandbox_name(project)
    if not operations.stop_sandbox(ctx, name):
        raise contract.stuck(name)
    recovery.start_checked(ctx, project, False)


def _collect(
    ctx: contract.Context, project: str, draft: Path, record: contract.ProjectRecord
) -> list[str]:
    """Write the archive into ``draft`` and check it; return what was left out."""
    limit = _max_bytes(record)
    found = seed_manifest(ctx, project)
    for attempt in (1, 2):
        number = os.open(draft, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(number, "w+b") as data:
            data.write(_seed_member(found))
            data.flush()
            _step(ctx, "copy")
            capped = cast(BinaryIO, sbx.Capped(data, limit))
            try:
                done = _walk(ctx, project, "pack", _tracked(found), capped)
            except sbx.TooMuch as error:
                raise contract.CabinError(
                    contract.Exit.REFUSED,
                    f"Nothing was kept: the backup is larger than {limit} bytes, "
                    "the size of the disk of the sandbox.",
                    next=contract.ASK_OWNER,
                ) from error
            if done.exit_code != _CHANGED or done.timed_out:
                _require_success(done, project)
                data.flush()
                os.fsync(data.fileno())
                _step(ctx, "check")
                return _capped(ctx, _verify(project, data), _tracked(found))
        if attempt == 1:
            _restart(ctx, project)
    raise contract.CabinError(
        contract.Exit.TEMPORARY,
        "Files of the project changed while they were read, also after the sandbox "
        "was stopped, so no backup was made.",
        next=f"cabin1 backup --project {project} --json",
        retryable=True,
    )


def _sync(folder: Path) -> None:
    number = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(number)
    finally:
        os.close(number)


def _write(
    ctx: contract.Context,
    project: str,
    origin: str,
    record: contract.ProjectRecord,
) -> contract.BackupRecord:
    """Write one backup; it gets its name only when it is complete and checked."""
    layout = contract.paths()
    item = contract.new_id()
    final = layout.backup(project, item)
    draft = final.with_suffix(".part")
    note = layout.backup_record(project, item)
    final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        skipped = _collect(ctx, project, draft, record)
        size, digest = _sum(draft)
        made = contract.BackupRecord(
            format=contract.FORMAT,
            id=item,
            project=project,
            sandbox_id=cast(str, record["sandbox_id"]),
            created_at=contract.timestamp(),
            origin=origin,
            size=size,
            sha256=digest,
            skipped=skipped,
            settings={
                "cpus": record["cpus"],
                "memory_gib": record["memory_gib"],
                "disk_gib": record["disk_gib"],
                "image_digest": record["image_digest"],
            },
            seed=record["seed"],
        )
        _step(ctx, "save")
        state.write_record(note, made)
        os.replace(draft, final)
        _sync(final.parent)
    except OSError as error:
        if error.errno not in (errno.ENOSPC, errno.EDQUOT):
            raise
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"Not enough disk space for a backup of project {project}.",
            next=contract.ASK_OWNER,
        ) from error
    finally:
        # The record goes first: a draft without one is cleaned up later.
        if not final.exists():
            state.delete_record(note)
        draft.unlink(missing_ok=True)
    return made


def create(ctx: contract.Context, project: str, origin: str) -> contract.BackupRecord:
    """Make a complete backup, or raise; a partial one is never returned.

    ``origin`` is agent, automatic, seed or published. A blocked sandbox is not
    started for it. The disk threshold is for the caller: ``rm`` has to be able
    to back up below it.
    """
    if origin not in ORIGINS:
        raise ValueError(f"not an origin of a backup: {origin!r}")
    record = state.load_project(project, ctx.warnings)
    if record is None:
        raise _unknown(project)
    if record["sandbox_id"] is None:
        raise contract.CabinError(
            contract.Exit.REFUSED,
            f"Project {project} has no recorded sandbox ID, so it is not backed up.",
            next=contract.ASK_OWNER,
        )
    before = ctx.changed
    try:
        with _sandbox(ctx, project):
            _sweep(project)
            ctx.changing()
            made = _write(ctx, project, origin, record)
            ctx.did_change()
    except contract.CabinError:
        ctx.changed = before  # nothing was kept, and the project was only read
        raise
    try:
        _retain(ctx, project, KEEP, {made["id"]})
    except (contract.CabinError, OSError) as error:
        ctx.warn(f"Old backups of project {project} were not removed: {error}")
    return made


# --- Comparing and restoring -------------------------------------------------


def _content_sum(archive: tarfile.TarFile, info: tarfile.TarInfo) -> str:
    content = cast(BinaryIO, archive.extractfile(info))
    digest = hashlib.sha256()
    for block in iter(lambda: content.read(_BLOCK), b""):
        digest.update(block)
    return digest.hexdigest()


def _listing_sum(path: Path) -> str:
    """Return the sum that the sandbox would give for the files of a backup."""
    lines: list[list[Any]] = []
    files: dict[str, str] = {}
    # pylint: disable-next=protected-access  # keeps no members in memory
    with open(path, "rb") as data, copy._archive(data) as (archive, members):
        for info in members:
            head, _, name = info.name.partition("/")
            if head != _FILES or not name:
                continue
            bits = info.mode & 0o777
            if info.isdir():
                lines.append(["d", name, bits])
            elif info.issym():
                lines.append(["l", name, info.linkname])
            else:
                files[info.name] = (
                    _content_sum(archive, info)
                    if info.isreg()
                    else files[info.linkname]
                )
                lines.append(["f", name, bits, files[info.name]])
    return hashlib.sha256(json.dumps(sorted(lines)).encode()).hexdigest()


def _same(
    ctx: contract.Context,
    project: str,
    record: contract.BackupRecord,
    found: manifest.Manifest | None,
) -> bool:
    """Compare the files of the running sandbox with a backup."""
    wanted = _listing_sum(contract.paths().backup(project, record["id"]))
    done = _walk(ctx, project, "digest", _tracked(found))
    _require_success(done, project)
    return done.stdout.decode("ascii", "replace").strip() == wanted


def unchanged(
    ctx: contract.Context, project: str, record: contract.BackupRecord
) -> bool:
    """Tell whether the project's files equal the backup, writing nothing.

    A backup that fails its checksum equals nothing.
    """
    if not _intact(project, record):
        ctx.warn(f"Backup {record['id']} of project {project} fails its checksum.")
        return False
    before = ctx.changed
    try:
        found = seed_manifest(ctx, project)
        with _sandbox(ctx, project):
            return _same(ctx, project, record, found)
    finally:
        ctx.changed = before  # the sandbox was only read


def _stored_seed(
    ctx: contract.Context, project: str, path: Path
) -> manifest.Manifest | None:
    """Return the seed manifest that a backup holds."""
    # pylint: disable-next=protected-access  # keeps no members in memory
    with open(path, "rb") as data, copy._archive(data) as (archive, members):
        first = next(members, None)
        if first is None or first.name != _SEED:
            raise _odd(project, "a backup without its first member")
        value = json.loads(cast(BinaryIO, archive.extractfile(first)).read())
    if value is None:
        return None
    found = manifest.from_record(value)
    if found is None:
        ctx.warn("The seed manifest of the backup is not valid; it was not restored.")
    return found


def restore_files(
    ctx: contract.Context, project: str, record: contract.BackupRecord
) -> None:
    """Put the files of a backup into the project's empty sandbox.

    They appear in one step, and the backup's seed manifest is saved on the
    host again. A project that already equals the backup is left as it is, so
    that a repeat succeeds; any other project that is not empty gives 5.
    """
    check(project, record)
    path = contract.paths().backup(project, record["id"])
    found = _stored_seed(ctx, project, path)
    with _sandbox(ctx, project):
        argv = ["python3", "-I", "-X", "utf8", "-c", _RESTORE, contract.new_id()]
        with open(path, "rb") as data:
            done = execute.run_inside(
                ctx,
                contract.sandbox_name(project),
                argv,
                state.load_limits().job_timeout_s,
                data,
            )
        if done.exit_code == _NOT_EMPTY and not done.timed_out:
            if not _same(ctx, project, record, found):
                raise contract.CabinError(
                    contract.Exit.CONFLICT,
                    f"Project {project} is not empty, so nothing was restored.",
                    next=contract.ASK_OWNER,
                )
        else:
            _require_success(done, project)
        if found is not None:
            manifest.save(project, found)
    ctx.did_change()


# --- Removing ----------------------------------------------------------------


def _sweep(project: str) -> None:
    """Remove unfinished files. The caller holds the project alone."""
    layout = contract.paths()
    for draft in _folder(project).glob("*.part"):
        item = draft.stem
        if not contract.valid_id(item):
            continue
        if not layout.backup(project, item).is_file():
            state.delete_record(layout.backup_record(project, item))
        draft.unlink(missing_ok=True)


def _remove(project: str, item: str) -> None:
    """Remove a backup; interrupted, the rest is an unfinished file."""
    layout = contract.paths()
    final = layout.backup(project, item)
    draft = final.with_suffix(".part")
    os.replace(final, draft)
    state.delete_record(layout.backup_record(project, item))
    draft.unlink()


def _noted(project: str, warnings: list[str]) -> set[str] | None:
    """Return the backups that unfinished operations need; None if unknown."""
    problems: list[str] = []
    found = operations.unfinished(project, problems)
    folder = contract.paths().project(project) / "operations"
    # A damaged record is renamed when it is first read, and then not listed.
    if any(folder.glob("*.json.damaged-*")):
        problems.append(f"An operation record of project {project} is damaged.")
    if problems:
        warnings.extend(problems)
        return None
    return {
        item for r in found if isinstance(item := r["data"].get("backup"), str) and item
    }


def _surplus(
    records: list[contract.BackupRecord], keep: int, protected: set[str]
) -> list[contract.BackupRecord]:
    """Return what retention does not keep; ``records`` are oldest first."""
    seen: dict[str, int] = {}
    surplus = []
    for record in reversed(records):
        origin = record["origin"]
        seen[origin] = seen.get(origin, 0) + 1
        most = keep if origin in _LIMITED else 1
        if seen[origin] > most and record["id"] not in protected:
            surplus.append(record)
    return surplus


def _retain(
    ctx: contract.Context, project: str, keep: int, protected: set[str]
) -> list[contract.BackupRecord]:
    """Apply retention (design 10) and return what was removed.

    The newest backup is always kept, whatever ``keep`` says.
    """
    noted = _noted(project, ctx.warnings)
    if noted is None:
        ctx.warn(
            f"No backup of project {project} was removed: it is not known which "
            "ones unfinished operations need."
        )
        return []
    records = _records(project, ctx.warnings)
    newest = {record["id"] for record in records[-1:]}
    surplus = _surplus(records, keep, protected | noted | newest)
    for record in surplus:
        ctx.changing()
        _remove(project, record["id"])
        ctx.did_change()
    return surplus


# --- Recovery points ---------------------------------------------------------


def _due(ctx: contract.Context, project: str) -> bool:
    """Tell what can be told without the sandbox about a recovery point."""
    if project not in state.list_projects():
        return False
    # A job runs, or other work holds the project.
    if locks.is_locked(contract.paths().job_lock(project)) or locks.holders(project):
        return False
    newest = latest(project, ctx.warnings)
    age = None if newest is None else age_s(newest["created_at"])
    if age is not None and age <= RECOVERY_AGE_S:
        return False
    # pylint: disable-next=protected-access  # the threshold of every new data
    sandboxes._check_disk(state.load_limits())
    return True


def recovery_point(ctx: contract.Context, project: str) -> None:
    """Back up after a command or job ended, if design 10 asks for it (D-15).

    It never fails the command and is skipped if the project is busy. Call it
    without holding the project. It returns once a worker has taken the project;
    the worker compares the files and copies them in the background.
    """
    # The worker takes the lock and the steps of ``backup``.
    own = contract.Context(COMMANDS[0], {"project": project, "wait": 0})
    try:
        if not _due(ctx, project):
            return
        worker.start(
            own,
            project,
            contract.JobKind.BACKUP,
            timeout_s=state.load_limits().job_timeout_s,
            task=_TASK,
            data={"origin": "automatic", "if_changed": True},
        )
    except contract.CabinError as error:
        if error.code is not contract.Exit.CONFLICT:  # busy: skipped
            ctx.warn(f"No recovery point was made: {error.message}")
    except Exception as error:  # pylint: disable=broad-exception-caught
        ctx.warn(f"No recovery point was made: {type(error).__name__}: {error}")
    finally:
        ctx.warnings.extend(own.warnings)  # what the start of the worker found


# --- The worker's part -------------------------------------------------------


def _backup_task(ctx: contract.Context, job: contract.JobRecord) -> int:
    """Make the backup of a job; the worker holds the project alone."""
    project = job["project"]
    if job["data"].get("if_changed"):
        newest = latest(project, ctx.warnings)
        if newest is not None and unchanged(ctx, project, newest):
            job["data"]["backup"] = None
            return 0
    record = state.load_project(project, ctx.warnings)
    if record is None:
        raise _unknown(project)
    failure: contract.CabinError | None = None
    with operations.operation(
        ctx, project, record["sandbox"], record["sandbox_id"]
    ) as operation:
        operation.note(job=job["id"])
        operation.step("record")
        try:
            job["data"]["backup"] = create(ctx, project, job["data"]["origin"])
        except contract.CabinError as error:
            failure = error  # a result: nothing is left to recover
    if failure:
        raise failure
    return 0


def _wait(ctx: contract.Context, project: str, job_id: str) -> contract.JobRecord:
    """Wait for the end of the job; its worker enforces the deadline."""
    notes: list[str] = []
    while True:
        job = worker.wait(project, job_id, 60, notes)
        if job["state"] != contract.JobState.RUNNING.value:
            ctx.warnings.extend(dict.fromkeys(notes))
            return job


def _require_backup(project: str, job: contract.JobRecord) -> contract.BackupRecord:
    """Return the backup of an ended job, or raise what ended it."""
    data = job["data"]
    if "error" in data:
        # pylint: disable-next=protected-access  # as the worker wrote it
        raise worker._from_data(data["error"])
    if job["state"] == contract.JobState.SUCCEEDED.value:
        return cast(contract.BackupRecord, data["backup"])
    if job["state"] == contract.JobState.TIMED_OUT.value:
        raise contract.CabinError(
            contract.Exit.TIMEOUT,
            "The backup reached its time limit.",
            next=contract.ASK_OWNER,
        )
    raise contract.CabinError(
        contract.Exit.TEMPORARY,
        f"The backup did not finish; job {job['id']} is {job['state']}.",
        next=f"cabin1 backup --project {project} --json",
        retryable=True,
    )


# --- The commands ------------------------------------------------------------


def _backup(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    # Before the worker, which would make lock files for an unknown project.
    if project not in state.list_projects():
        raise _unknown(project)
    limits = state.load_limits()
    # pylint: disable-next=protected-access  # the threshold of every new data
    sandboxes._check_disk(limits)
    started = worker.start(
        ctx,
        project,
        contract.JobKind.BACKUP,
        timeout_s=limits.job_timeout_s,
        task=_TASK,
        data={"origin": "agent"},
    )
    with execute.audited(ctx, project, {"job": started["id"]}):
        job = _wait(ctx, project, started["id"])
        ctx.warnings.extend(job["data"].get("warnings", []))
        made = _require_backup(project, job)
    shown = ("id", "created_at", "origin", "size", "sha256", "skipped")
    return {
        "project": project,
        "job": job["id"],
        "backup": {name: cast(dict[str, Any], made)[name] for name in shown},
    }


def _recover(ctx: contract.Context, record: contract.OperationRecord) -> list[str]:
    """Settle an interrupted ``backup``: its own file goes, older ones stay."""
    ctx.step("cleanup")
    project = record["project"]
    ctx.changing()
    _sweep(project)
    job_id: Any = record["data"].get("job")
    if isinstance(job_id, str) and contract.valid_id(job_id):
        # pylint: disable-next=protected-access  # as for a lost ``run``
        jobs._write_lost(ctx, project, job_id)
    ctx.did_change()
    return [f"An interrupted backup of project {project} was cleaned up."]


def _repair(ctx: contract.Context, project: str | None) -> list[str]:
    """Remove unfinished files that no record of ``backup`` leads to.

    A backup inside another command leaves them when it is killed.
    """
    found = contract.paths().projects.glob(f"{project or '*'}/backups/*.part")
    done = []
    for name in sorted({path.parent.parent.name for path in found}):
        if not contract.valid_project(name):
            continue
        holder: contract.Active = {
            "id": contract.new_id(),
            "command": ctx.command.label,
            "deadline": None,
        }
        try:
            with locks.project_lock(name, contract.Lock.EXCLUSIVE, 0, holder):
                ctx.changing()
                _sweep(name)
                ctx.did_change()
        except contract.CabinError as error:
            if error.code is not contract.Exit.CONFLICT:
                raise
            continue  # a backup is being written
        done.append(f"Unfinished backup files of project {name} were removed.")
    return done


def _prune(ctx: contract.Context) -> dict[str, Any]:
    """Remove old backups, for the owner."""
    project: str = ctx.args["project"]
    keep: int = KEEP if ctx.args["keep"] is None else ctx.args["keep"]
    presence.require(f"remove old backups of project {project}, keeping {keep} each")
    # A removed project keeps its backups and can be pruned.
    if project not in state.list_projects() and not _folder(project).is_dir():
        raise _unknown(project)
    limits = state.load_limits()
    wait: int | None = ctx.args["wait"]
    wait_s = limits.lock_wait_s if wait is None else wait
    with operations.using(ctx, project, ctx.command.lock, wait_s):
        record = state.load_project(project, ctx.warnings)
        sandbox_id = record["sandbox_id"] if record else None
        with execute.audited(ctx, project, {"keep": keep}):
            with operations.operation(
                ctx, project, contract.sandbox_name(project), sandbox_id
            ) as operation:
                operation.step("prune")
                _sweep(project)
                removed = _retain(ctx, project, keep, set())
        left = [r["id"] for r in _records(project, [])]
    return {
        "project": project,
        "removed": [r["id"] for r in removed],
        "kept": left,
        "freed_bytes": sum(r["size"] for r in removed),
    }


_PROJECT = contract.Option("--project", contract.Kind.PROJECT, required=True)

TASKS = {_TASK: _backup_task}
REPAIRS = (_repair,)
COMMANDS = (
    contract.Command(
        name="backup",
        handler=_backup,
        lock=contract.Lock.EXCLUSIVE,
        steps=("record", "copy", "check", "save"),
        options=(_PROJECT,),
        example=("--project", "t-1"),
        needs_project=True,
        uses_sandbox=True,
        recover=_recover,
        recovery_steps=("cleanup",),
    ),
    contract.Command(
        name="backup prune",
        handler=_prune,
        lock=contract.Lock.EXCLUSIVE,
        steps=("prune",),
        options=(_PROJECT, contract.Option("--keep", contract.Kind.INT)),
        example=("--project", "t-1"),
        owner_only=True,
        needs_sbx=False,
    ),
)
