"""Seed manifest and excluded paths (unit D1, design 10 and 12 point 3).

The manifest lists every tracked path of the base commit with its mode and
object name, and says which paths were not copied into the sandbox and why.
``from_tree`` builds it, also to rebuild a lost one from the mirror; ``save``
and ``load`` keep it on the host, ``as_record`` and ``from_record`` carry it in
a backup. ``diff`` compares the files of a project with it.

Excluded paths are those inside a generated folder. The owner can replace the
shipped list with ``"excluded": [names]`` in ``config.json``.

A path that is not UTF-8 is kept with surrogate escapes, so that the publishing
rules of ``cabin1.paths`` see it and refuse it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from cabin1 import contract, state

DEFAULT_EXCLUDED: tuple[str, ...] = (
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".cache",
    ".npm",
)
# Why a tracked path is not copied; "" for a file that is.
_REASONS = ("", "excluded", "lfs", "submodule")
_GITLINK = "160000"
_OBJECT = r"[0-9a-f]{40}|[0-9a-f]{64}"
# One entry of "git ls-tree -r -z -l": mode, type, object, size and path.
_ENTRY = re.compile(
    rf"([0-7]{{6}}) (blob|commit) ({_OBJECT}) +([0-9]+|-)\t(.+)".encode(), re.DOTALL
)
# A pointer file of Git LFS is smaller than this.
_POINTER_MOST = 1024
_POINTER = re.compile(
    rb"version https://(?:git-lfs|hawser)\.github\.com/spec/v1\n"
    rb"(?=(?:.*\n)*?oid sha256:[0-9a-f]{64}\n)"
    rb"(?=(?:.*\n)*?size [0-9]+\n)"
)


@dataclass(frozen=True)
class Item:
    """One tracked path of the base commit.

    ``blob`` is the object name; for a submodule it is that of its commit.
    """

    path: str
    mode: str
    blob: str
    skipped: str = ""  # excluded, lfs or submodule; "" for a seeded file


@dataclass(frozen=True)
class Manifest:
    """What was seeded from which commit."""

    repo: str
    ref: str
    commit: str
    items: tuple[Item, ...]

    def seeded(self) -> tuple[Item, ...]:
        """Return the files that are copied into the sandbox."""
        return tuple(item for item in self.items if not item.skipped)

    def skipped(self) -> tuple[Item, ...]:
        """Return the tracked paths that are not copied."""
        return tuple(item for item in self.items if item.skipped)


@dataclass(frozen=True)
class Changes:
    """How the files of a project differ from the manifest; each part sorted.

    ``conflicts`` are new paths at, below or in place of a skipped one, with
    that item; the base commit is kept there. A change at a submodule has to be
    refused.
    """

    added: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    conflicts: tuple[tuple[str, Item], ...] = ()


def excluded_names() -> tuple[str, ...]:
    """Return the names of the excluded folders."""
    path = contract.paths().config
    config = state.read_record(path, [])
    if config is None or "excluded" not in config:
        return DEFAULT_EXCLUDED
    names = config["excluded"]
    if not isinstance(names, list) or not all(
        isinstance(name, str) and name not in ("", ".", "..") and "/" not in name
        for name in names
    ):
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"In {path}, excluded is not a list of folder names.",
            next=contract.ASK_OWNER,
        )
    return tuple(names)


def is_excluded(path: str, names: Collection[str], *, folder: bool = False) -> bool:
    """Tell whether a path is in an excluded folder.

    With ``folder`` the path is a folder itself, which may be an excluded one.
    """
    parts = path.split("/")
    return any(part in names for part in (parts if folder else parts[:-1]))


def is_lfs_pointer(content: bytes) -> bool:
    """Tell whether a file is a Git LFS pointer."""
    return len(content) < _POINTER_MOST and _POINTER.match(content) is not None


def blob_hash(content: bytes, like: str) -> str:
    """Return the Git object name of a file, in the format of the name ``like``."""
    digest = hashlib.new("sha256" if len(like) == 64 else "sha1", usedforsecurity=False)
    digest.update(b"blob %d\0" % len(content))
    digest.update(content)
    return digest.hexdigest()


def _bad_listing() -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.ERROR,
        "The listing of the base commit is not that of git ls-tree -r -z -l.",
        next=contract.ASK_OWNER,
    )


def _entries(listing: bytes) -> Iterator[re.Match[bytes]]:
    if listing and not listing.endswith(b"\0"):
        raise _bad_listing()
    for record in listing.split(b"\0")[:-1]:
        found = _ENTRY.fullmatch(record)
        if found is None:
            raise _bad_listing()
        yield found


def from_tree(
    seed: contract.SeedInfo,
    listing: bytes,
    read_blob: Callable[[str], bytes],
    excluded: Collection[str],
) -> Manifest:
    """Build the manifest of a commit.

    ``listing`` is the output of ``git ls-tree -r -z -l --full-tree COMMIT``.
    ``read_blob`` returns the content of an object; it is asked only for files
    that are small enough to be an LFS pointer.
    """
    items = []
    for found in _entries(listing):
        mode, kind, blob, size = (part.decode("ascii") for part in found.groups()[:4])
        path = found[5].decode("utf-8", "surrogateescape")
        if kind == "commit":
            skipped = "submodule"
        elif size == "-":
            raise _bad_listing()
        elif is_excluded(path, excluded):
            skipped = "excluded"
        elif (
            mode.startswith("100")
            and int(size) < _POINTER_MOST
            and is_lfs_pointer(read_blob(blob))
        ):
            skipped = "lfs"
        else:
            skipped = ""
        items.append(Item(path, mode, blob, skipped))
    return Manifest(seed["repo"], seed["ref"], seed["commit"], tuple(items))


def as_record(manifest: Manifest) -> dict[str, Any]:
    """Return the manifest as a record, for the state folder and for a backup."""
    return {
        "format": contract.FORMAT,
        "repo": manifest.repo,
        "ref": manifest.ref,
        "commit": manifest.commit,
        "items": [
            [item.path, item.mode, item.blob, item.skipped] for item in manifest.items
        ],
    }


def _item(value: Any) -> Item | None:
    if not isinstance(value, list) or len(value) != 4:
        return None
    if not all(isinstance(part, str) for part in value):
        return None
    path, mode, blob, skipped = value
    good = (
        all(part not in ("", ".", "..") for part in path.split("/"))
        and "\0" not in path
        and re.fullmatch(r"1[0-7]{5}", mode)
        and re.fullmatch(_OBJECT, blob)
        and skipped in _REASONS
        and (mode == _GITLINK) == (skipped == "submodule")
    )
    return Item(path, mode, blob, skipped) if good else None


def from_record(record: Mapping[str, Any]) -> Manifest | None:
    """Return the manifest of a record, or None if the record is not one."""
    repo, ref, commit = (record.get(name) for name in ("repo", "ref", "commit"))
    listed = record.get("items")
    if record.get("format") != contract.FORMAT or not isinstance(listed, list):
        return None
    if not (isinstance(repo, str) and isinstance(ref, str) and isinstance(commit, str)):
        return None
    items = [item for item in map(_item, listed) if item is not None]
    if len(items) != len(listed):
        return None
    return Manifest(repo, ref, commit, tuple(items))


def save(project: str, manifest: Manifest) -> None:
    """Write the manifest of a project."""
    state.write_record(contract.paths().seed_manifest(project), as_record(manifest))


def load(project: str, warnings: list[str]) -> Manifest | None:
    """Return the manifest of a project, or None if there is none to use.

    It can be rebuilt from the base commit, so a damaged or invalid one is only
    reported in ``warnings``. A file of a newer cabin1 raises exit code 3.
    """
    path = contract.paths().seed_manifest(project)
    notes: list[str] = []
    try:
        record = state.read_record(path, notes)
    except state.Damaged as error:
        warnings.append(error.message)
        return None
    warnings.extend(notes)
    if record is None:
        return None
    found = from_record(record)
    if found is None:
        warnings.append(f"The seed manifest {path} is not valid.")
    return found


def _normal(mode: str) -> str:
    """Return the mode that a copy of a file has; old trees hold others."""
    if mode in ("120000", _GITLINK):
        return mode
    return "100755" if int(mode, 8) & 0o111 else "100644"


def _above(path: str) -> Iterator[str]:
    """Yield the folders that hold a path."""
    for at, letter in enumerate(path):
        if letter == "/":
            yield path[:at]


def diff(
    manifest: Manifest,
    current: Mapping[str, tuple[str, str]],
    excluded: Collection[str],
) -> Changes:
    """Compare the files of a project with the manifest.

    ``current`` maps each file and link to its mode and object name
    (``blob_hash``). Only a seeded path can be deleted, and an excluded one
    never is. New files in excluded folders are left out.
    """
    seeded = {item.path: item for item in manifest.seeded()}
    kept = {item.path: item for item in manifest.skipped()}
    folders = {above: item for item in kept.values() for above in _above(item.path)}
    added, modified, conflicts = [], [], []
    for path, (mode, blob) in sorted(current.items()):
        item = seeded.get(path)
        if item is not None:
            if (_normal(mode), blob) != (_normal(item.mode), item.blob):
                modified.append(path)
            continue
        if is_excluded(path, excluded):
            continue
        held = kept.get(path) or folders.get(path)
        held = held or next((kept[at] for at in _above(path) if at in kept), None)
        if held is None:
            added.append(path)
        else:
            conflicts.append((path, held))
    deleted = sorted(
        path
        for path in seeded
        if path not in current and not is_excluded(path, excluded)
    )
    return Changes(tuple(added), tuple(modified), tuple(deleted), tuple(conflicts))
