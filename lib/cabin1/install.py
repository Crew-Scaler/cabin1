"""``cabin1 install`` (unit D5, design sections 8, 9 and 11).

A worker carries the install out. Packages are downloaded in an install sandbox
of the project's image, which gets only the dependency files and, for the time of
the download, read access to the registries in ``share/registries.json``. A
watchdog of its own (``cabin1.watchdog``) deletes that sandbox if cabin1 is gone.
The packages are streamed into a folder beside the project in the project sandbox
and replaced there as one set (``cabin1.packages``). Everything that either
sandbox says is untrusted and checked here; nothing of it is written on the host.
"""

# Declarations of different units look alike on purpose. The unit's two modules
# are fixed, and everything here is one command.
# pylint: disable=duplicate-code,too-many-lines
from __future__ import annotations

import base64
import codecs
import glob
import json
import os
import posixpath
import re
import secrets
import tempfile
import threading
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, BinaryIO, cast
from urllib.parse import unquote, urlsplit

from cabin1 import (
    contract,
    create,
    defaults,
    execute,
    jobrecords,
    lockfile,
    locks,
    operations,
    packages,
    paths,
    recovery,
    sbx,
    scan,
    state,
    watchdog,
    worker,
)

_TASK = "install"
GIB = 1024**3
# One try and up to three more after a network error (design section 8).
_ATTEMPTS = 4
# How deep local packages may name further local packages.
_ROUNDS = 50
# A command may run this long past the deadline of the job, so that it is the
# worker that ends the install there, and records it as timed out.
_GRACE_S = 5
# What an uninterrupted install passes, each also when there is nothing to do.
STEPS = (
    "export",
    "create",
    "rules",
    "copy",
    "install",
    "stream",
    "delete",
    "replace",
    *packages.STEPS,
    "build",
)
_PACKAGE_NAME = re.compile(
    r"(?=.{1,214}\Z)(?:@[A-Za-z0-9~-][A-Za-z0-9._~-]*/)?[A-Za-z0-9~-][A-Za-z0-9._~-]*"
)

# The dependency files at the top of a project, and what each one is.
_ROOT_FILES = {
    "pyproject.toml": "pyproject",
    "uv.lock": "uvlock",
    "uv.toml": "plain",
    "requirements.txt": "requirements",
    "package.json": "package",
    "package-lock.json": "npmlock",
    "npm-shrinkwrap.json": "npmlock",
    ".npmrc": "plain",
}
# The manifests that a pattern of a workspace may find.
_MANIFESTS = {"package.json": "package", "pyproject.toml": "pyproject"}
_ARCHIVES = (".whl", ".tar.gz", ".tgz", ".tar", ".zip")
# A requirements file is read line by line; a larger one is refused.
_REQUIREMENTS_BYTES = 4 * 1024 * 1024
# What ``-r`` and ``-c`` may name: no other file of the project is copied.
_INCLUDABLE = (".txt", ".in")
_INCLUDES = frozenset({"-r", "--requirement", "-c", "--constraint"})
# The options of pip that a requirements file may use; none of them makes pip
# build from source. pip also takes a shortened name, so only these exact ones
# pass. ``--no-binary`` and ``-e`` are not among them.
_FLAGS = frozenset({"--no-index", "--prefer-binary", "--pre", "--require-hashes"})
_VALUED = _INCLUDES | {
    "-i",
    "--index-url",
    "--extra-index-url",
    "-f",
    "--find-links",
    "--trusted-host",
    "--only-binary",
    "--hash",
}
# A requirement by name, with extras and versions, or by address. Nothing in
# these patterns backtracks, so no line takes long.
_PACKAGE = r"[A-Za-z0-9][A-Za-z0-9._-]*+\s*+(?:\[[A-Za-z0-9._, -]*+\]\s*+)?+"
_VERSION = r"(?:===|==|!=|<=|>=|~=|<|>)\s*+[A-Za-z0-9.*+!_-]++"
_NAMED = re.compile(rf"{_PACKAGE}\(?+\s*+(?:{_VERSION}\s*+(?:,\s*+)?+)*+\)?+")
_ADDRESSED = re.compile(rf"(?:{_PACKAGE}@\s*+)?+(https://\S++)")
# A name with such an end is a file to pip, not a package.
_PIP_FILES = (".whl", ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz") + (
    ".tar.xz",
    ".txz",
    ".tlz",
    ".tar.lz",
    ".tar.lzma",
)
# How pip finds that a file is in another encoding (PEP 263).
_CODING = re.compile(rb"coding[:=]\s*([-\w.]+)")
_UTF8 = (b"utf-8", b"utf8", b"ascii", b"us-ascii")
# What the tools say if the lockfile does not fit the manifest.
_MISMATCH = re.compile(
    r"needs to be updated|`--locked` was provided|Unable to find lockfile"
    r"|can only install packages when your package\.json"
    r"|can only install with an existing"
)
# Installs without the project's own packages; npm runs no package scripts.
_COMMANDS = {
    "uv": (("uv", "sync", "--locked", "--no-install-project", "--no-install-local"),),
    "npm": (("npm", "ci", "--ignore-scripts", "--audit=false"),),
    "pip": (
        ("python3", "-m", "venv", ".venv"),
        (".venv/bin/python", "-m", "pip", "install")
        + ("--require-hashes", "-r", "requirements.txt"),
    ),
}

# The scripts run with the Python of the sandbox image, isolated (-I).

# Argument: {"paths": [...], "globs": [...]}. Prints one JSON line for each file
# that is there, or for the link on the way to it.
_EXPORT = """
import base64, glob, json, os, sys

spec = json.loads(sys.argv[1])
found = list(spec["paths"])
for pattern in spec["globs"]:
    for name in sorted(glob.glob(pattern, recursive=True)):
        if not {"node_modules", ".venv"} & set(name.split("/")):
            found.append(name)
for path in dict.fromkeys(found):
    parts = path.split("/")
    for end in range(1, len(parts) + 1):
        parent = "/".join(parts[:end])
        if os.path.islink(parent):
            print(json.dumps({"path": parent, "kind": "link"}))
            break
    else:
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                data = base64.b64encode(handle.read()).decode()
            print(json.dumps({"path": path, "data": data}))
"""
# Input: [{"path": ..., "data": base64}]; each file has to be new.
_WRITE = """
import base64, json, os, sys

for item in json.load(sys.stdin):
    path = item["path"]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "xb") as handle:
        handle.write(base64.b64decode(item["data"]))
"""
# Argument: folders; prints those that are there.
_WHICH = """
import json, os, sys

found = json.loads(sys.argv[1])
print(json.dumps([p for p in found if os.path.isdir(p) and not os.path.islink(p)]))
"""
# Arguments: the package folders. Every file is sent in full: no hard links.
_PACK = """
import sys, tarfile


class Pack(tarfile.TarFile):
    def gettarinfo(self, *args, **options):
        self.inodes.clear()
        return super().gettarinfo(*args, **options)


def plain(member):
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


out = sys.stdout.buffer
with Pack.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as archive:
    for folder in sys.argv[1:]:
        archive.add(folder, filter=plain)
"""
# Argument: {"stage": ..., "folders": [...]}; the input is the archive of the
# install sandbox, which is not trusted. Only folders, files and links below the
# named folders are made. Links are made last, and nothing is made through one.
_UNPACK = """
import json, os, shutil, sys, tarfile

spec = json.loads(sys.argv[1])
stage, folders = spec["stage"], spec["folders"]
os.mkdir(stage)
root = os.path.realpath(stage)
links = []


def refuse(name):
    sys.exit("Refused in the stream of packages: " + repr(name))


def place(name):
    path = os.path.join(root, name)
    parent = os.path.dirname(path)
    if os.path.realpath(parent) != parent:
        refuse(name)
    os.makedirs(parent, exist_ok=True)
    return path


with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
    for member in archive:
        name = member.name
        below = any(name.startswith(folder + "/") for folder in folders)
        if {"", ".", ".."} & set(name.split("/")):
            refuse(name)
        if not (below or name in folders and member.isdir()):
            refuse(name)
        if member.issym():
            links.append((name, member.linkname))
        elif member.isdir():
            path = place(name)
            os.makedirs(path, exist_ok=True)
        elif member.isreg() and not member.issparse():
            path = place(name)
            with open(path, "xb") as handle:
                shutil.copyfileobj(archive.extractfile(member), handle)
            os.chmod(path, 0o755 if member.mode & 0o111 else 0o644)
        else:
            refuse(name)
for name, target in links:
    os.symlink(target, place(name))
while sys.stdin.buffer.read(1 << 20):
    pass  # what follows the archive
"""


def _again(project: str, args: Mapping[str, Any]) -> str:
    """The command line that was given, to run it again."""
    words = ["cabin1", "install", "--project", project]
    if args.get("update_lockfile"):
        words.append("--update-lockfile")
    if args.get("upgrade"):
        words += ["--upgrade", args["upgrade"]]
    return " ".join([*words, "--json"])


def _with_new_lockfile(project: str) -> str:
    return f"cabin1 install --project {project} --update-lockfile --json"


def _temporary(message: str, next_: str, **data: Any) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.TEMPORARY,
        message,
        next=next_,
        retryable=True,
        retry_after_s=60,
        data=data or None,
    )


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


def _unacceptable(what: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.COMMAND_FAILED,
        f"{what} is not acceptable; the previous packages are unchanged.",
        next=contract.ASK_OWNER,
    )


def _registries(manager: str) -> list[str]:
    """Return the hosts that a manager may read, from ``share/registries.json``."""
    text = (contract.share_dir() / "registries.json").read_text("utf-8")
    hosts: list[str] = json.loads(text)["registries"][manager]
    if not all(f"{host}:443" in defaults.REGISTRY_HOSTS for host in hosts):
        raise contract.CabinError(
            contract.Exit.ERROR,
            "share/registries.json names a host that is not a registry of design 8.",
            next=contract.ASK_OWNER,
        )
    return hosts


# --- Which files are dependency files ----------------------------------------


def _join(folder: str, text: str) -> str:
    """Return the project path that ``text`` names from ``folder``."""
    joined = posixpath.normpath(posixpath.join(folder, text))
    if joined.startswith(("/", "~")) or joined == ".." or joined.startswith("../"):
        raise _refused(
            f"A dependency file names {text!r}, which is outside the project; only "
            "files of the project are installed from."
        )
    return "" if joined == "." else joined


def _parsed(path: str, data: bytes, project: str) -> dict[str, Any]:
    """Return the content of a manifest or lockfile."""
    toml = path.endswith((".toml", ".lock"))
    try:
        text = data.decode("utf-8")
        found = tomllib.loads(text) if toml else json.loads(text)
        if not isinstance(found, dict):
            raise ValueError("not a table")
    except (ValueError, RecursionError) as error:
        raise contract.CabinError(
            contract.Exit.INVALID,
            f"{path} cannot be read: it is not valid {'TOML' if toml else 'JSON'}.",
            next=execute.look(project),
        ) from error
    return found


def _table(value: Any, *keys: str) -> Any:
    """Return a value in nested tables, or None."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _words(value: Any) -> list[str]:
    return [w for w in value if isinstance(w, str)] if isinstance(value, list) else []


@dataclass
class _Wanted:
    """Files and patterns that are still to be copied, with what each one is."""

    files: dict[str, str]
    patterns: dict[str, str]

    def local(self, folder: str, text: str, manifest: str) -> None:
        """A local dependency: an archive, or a folder with its manifest."""
        path = _join(folder, text)
        if path.endswith(_ARCHIVES):
            self.files[path] = "plain"
        else:
            self.files[posixpath.join(path, manifest)] = _MANIFESTS[manifest]

    def member(self, folder: str, pattern: str, manifest: str) -> None:
        """Members of a workspace."""
        found = _join(glob.escape(folder), posixpath.join(pattern, manifest))
        self.patterns[found] = _MANIFESTS[manifest]


def _of_package(found: dict[str, Any], folder: str, wanted: _Wanted) -> None:
    spaces = found.get("workspaces")
    if isinstance(spaces, dict):
        spaces = spaces.get("packages")
    for pattern in _words(spaces):
        if not pattern.startswith("!"):
            wanted.member(folder, pattern, "package.json")
    for kind in ("dependencies", "devDependencies", "optionalDependencies"):
        needed = found.get(kind)
        for value in needed.values() if isinstance(needed, dict) else ():
            if not isinstance(value, str):
                continue
            path = re.sub(r"^(?:file|link):", "", value)
            if path != value or value.startswith(("./", "../", "/", "~/")):
                wanted.local(folder, path, "package.json")


def _of_npm_lock(found: dict[str, Any], folder: str, wanted: _Wanted) -> None:
    listed = found.get("packages")
    for key, entry in listed.items() if isinstance(listed, dict) else ():
        if key and "node_modules" not in key.split("/"):
            wanted.local(folder, key, "package.json")
        resolved = _table(entry, "resolved")
        if not isinstance(resolved, str):
            continue
        if _table(entry, "link"):
            wanted.local(folder, resolved, "package.json")
        elif resolved.startswith("file:"):
            wanted.local(folder, resolved.removeprefix("file:"), "package.json")


def _of_pyproject(found: dict[str, Any], folder: str, wanted: _Wanted) -> None:
    for pattern in _words(_table(found, "tool", "uv", "workspace", "members")):
        wanted.member(folder, pattern, "pyproject.toml")
    sources = _table(found, "tool", "uv", "sources")
    for source in sources.values() if isinstance(sources, dict) else ():
        for one in source if isinstance(source, list) else [source]:
            path = _table(one, "path")
            if isinstance(path, str):
                wanted.local(folder, path, "pyproject.toml")


def _of_uv_lock(found: dict[str, Any], folder: str, wanted: _Wanted) -> None:
    listed = found.get("package")
    for package in listed if isinstance(listed, list) else ():
        for kind in ("editable", "directory", "virtual", "path"):
            path = _table(package, "source", kind)
            if isinstance(path, str):
                wanted.local(folder, path, "pyproject.toml")


_READERS = {
    "package": _of_package,
    "npmlock": _of_npm_lock,
    "pyproject": _of_pyproject,
    "uvlock": _of_uv_lock,
}


# --- Requirements files -------------------------------------------------------


def _without_comment(line: str) -> str:
    at = line.find("#")
    while at > 0 and not line[at - 1].isspace():
        at = line.find("#", at + 1)
    return (line if at < 0 else line[:at]).strip()


def _lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield the lines as pip joins them, without comments, with their numbers."""
    first = 0
    parts: list[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not (line or parts):
            continue
        comment = line.lstrip().startswith("#")
        if line.endswith("\\") and not comment:
            first = first or number
            parts.append(line.strip("\\"))
            continue
        parts.append(" " + line if comment else line)
        yield first or number, _without_comment("".join(parts))
        first, parts = 0, []
    if parts:
        yield first, _without_comment("".join(parts))


def _takes_a_wheel(requirement: str) -> bool:
    """Tell whether pip gets this from an index or as a wheel, never as source."""
    if "${" in requirement:  # pip puts in what the variable holds
        return False
    # As pip does it: an address may hold ";", so its marker starts at "; ".
    scheme = requirement.split(":", 1)[0].lower()
    mark = "; " if scheme in ("http", "https", "file", "ftp") else ";"
    wanted = requirement.split(mark, 1)[0].strip()
    address = _ADDRESSED.fullmatch(wanted)
    if address:
        try:
            path = unquote(urlsplit(address[1]).path)
        except ValueError:
            return False
        stem, suffix = posixpath.splitext(posixpath.basename(path.rstrip("/")))
        return suffix == ".whl" and not stem.lower().endswith(".tar")
    if not _NAMED.fullmatch(wanted):
        return False
    return not wanted.split("[", 1)[0].strip().lower().endswith(_PIP_FILES)


def _of_line(line: str, refuse: Callable[[str], contract.CabinError]) -> Iterator[str]:
    """Check one line of a requirements file; yield what it includes."""
    words = line.split(" ")  # pip parts a requirement from its options like this
    start = next(
        (at for at, word in enumerate(words) if word.startswith("-")), len(words)
    )
    requirement = " ".join(words[:start]).strip()
    if requirement and not _takes_a_wheel(requirement):
        raise refuse(
            "names neither a package of an index nor a wheel at an https address, "
            "so pip could build it from source"
        )
    options = " ".join(words[start:])
    if set("\"'\\") & set(options):
        raise refuse("has quotes or a backslash in its options")
    rest = iter(options.split())
    for word in rest:
        if word.startswith("--"):
            name, equals, value = word.partition("=")
            given = bool(equals)
        else:
            name, value = word[:2], word[2:]
            given = bool(value)
        if name in _FLAGS and not given:
            continue
        if name in _VALUED and not given:
            value = next(rest, "")
        if name not in _VALUED or not (given or value):
            raise refuse("has an option of pip that cabin1 does not allow")
        if name == "--only-binary" and (":none:" in value or "${" in value):
            raise refuse("turns off that only wheels are installed")
        if name in _INCLUDES:
            if ":" in value or "${" in value or not value.endswith(_INCLUDABLE):
                raise refuse(
                    "includes something else than a requirements file of the "
                    "project, which ends in .txt or .in"
                )
            yield value


def _includes(path: str, data: bytes) -> Iterator[str]:
    """Check a requirements file that pip reads; yield the files that it includes.

    What is refused is named by its line only: it may hold a credential, and the
    files are not scanned for those yet.
    """
    if len(data) > _REQUIREMENTS_BYTES:
        raise _refused(
            f"{path} is larger than {_REQUIREMENTS_BYTES // 1024**2} MiB, the most "
            "for a requirements file."
        )
    data = data.removeprefix(codecs.BOM_UTF8)
    declared = [
        found[1].lower()
        for line in data.split(b"\n", 2)[:2]
        if line.startswith(b"#") and (found := _CODING.search(line))
    ]
    try:
        if not set(declared) <= set(_UTF8):
            raise ValueError("another encoding")
        text = data.decode("utf-8")
    except ValueError as error:
        raise _refused(
            f"{path} is not in UTF-8, so what pip would read in it cannot be checked."
        ) from error
    for number, line in _lines(text):

        def refuse(why: str, number: int = number) -> contract.CabinError:
            return _refused(f"Line {number} of {path} {why}.")

        yield from _of_line(line, refuse)


def _named_by(path: str, role: str, data: bytes, project: str) -> _Wanted:
    """Return the files that a dependency file names."""
    wanted = _Wanted({}, {})
    folder = posixpath.dirname(path)
    if role == "requirements":
        for name in _includes(path, data):
            wanted.files[_join(folder, name)] = "requirements"
    elif role in _READERS:
        _READERS[role](_parsed(path, data, project), folder, wanted)
    return wanted


def _exported(
    output: bytes, asked: Sequence[str], patterns: Sequence[str]
) -> dict[str, bytes]:
    """Check what the project sandbox sent for the files that were asked for."""
    names = {posixpath.basename(pattern) for pattern in patterns}
    found = {}
    for line in output.splitlines():
        try:
            item = json.loads(line)
            path = item["path"]
            if paths.safe_relative(path).as_posix() != path or paths.problems(
                [paths.Entry(path, "file")]
            ):
                raise ValueError(path)
            if item.get("kind") == "link":
                raise _refused(
                    f"{path} is a symbolic link; dependency files are not copied "
                    "through links."
                )
            if path not in asked and posixpath.basename(path) not in names:
                raise ValueError(path)
            found[path] = base64.b64decode(item["data"], validate=True)
        except contract.CabinError as error:
            if error.code is contract.Exit.REFUSED:
                raise
            raise _unacceptable("A file name that the project sandbox sent") from error
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise _unacceptable("The answer of the project sandbox") from error
    return found


# --- What has to be done ------------------------------------------------------


@dataclass(frozen=True)
class _Plan:
    """The package managers of a project and what each one has to do."""

    managers: tuple[str, ...]
    update: tuple[str, ...]  # those that choose versions first
    upgrade: str | None


def _lockfile(manager: str, files: Mapping[str, bytes]) -> str:
    """Return the name of the lockfile that the manager uses."""
    if manager == "uv":
        return "uv.lock"
    if manager == "pip":
        return "requirements.txt"
    found = "npm-shrinkwrap.json"
    return found if found in files else "package-lock.json"


def _locked_names(manager: str, files: Mapping[str, bytes]) -> set[str]:
    data = files.get(_lockfile(manager, files))
    if data is None:
        return set()
    return lockfile.locked_names(manager, data)


def _upgraded(managers: list[str], name: str, files: Mapping[str, bytes]) -> list[str]:
    """Return the managers whose lockfile has the package."""
    if len(managers) < 2:
        return managers
    found = [
        manager
        for manager in managers
        if (re.sub(r"[-_.]+", "-", name).lower() if manager == "uv" else name)
        in _locked_names(manager, files)
    ]
    if not found:
        raise contract.CabinError(
            contract.Exit.INVALID,
            f"{name} is in no lockfile of the project.",
            next=contract.ASK_OWNER,
        )
    return found


def _plan(
    files: Mapping[str, bytes], args: Mapping[str, Any], ctx: contract.Context
) -> _Plan:
    """Choose the package managers; refuse what cannot be installed."""
    project = args["project"]
    python = None
    if "uv.lock" in files:
        python = "uv"
    elif "requirements.txt" in files:
        python = "pip"
    elif "pyproject.toml" in files:
        manifest = _parsed("pyproject.toml", files["pyproject.toml"], project)
        python = "uv" if "project" in manifest else None
    node = "npm" if "package.json" in files else None
    managers = tuple(name for name in (python, node) if name)
    upgrade = args.get("upgrade")
    if not (args.get("update_lockfile") or upgrade):
        for manager in managers:
            if _lockfile(manager, files) not in files:
                raise contract.CabinError(
                    contract.Exit.NOT_FOUND,
                    f"The project has no {_lockfile(manager, files)}.",
                    next=_with_new_lockfile(project),
                )
        return _Plan(managers, (), None)
    choosers = [name for name in managers if name != "pip"]
    if managers and not choosers:
        raise contract.CabinError(
            contract.Exit.INVALID,
            "cabin1 does not choose versions for requirements files; change "
            "requirements.txt, with its hashes, and run install again.",
            next=f"cabin1 install --project {project} --json",
        )
    if "pip" in managers:
        ctx.warn("The versions of requirements.txt are installed as they are.")
    if upgrade:
        choosers = _upgraded(choosers, upgrade, files)
    return _Plan(managers, tuple(choosers), upgrade)


# --- The task of the worker ---------------------------------------------------


def _running(client: sbx.Sbx) -> list[str]:
    """Return the sandboxes that take a place, stuck ones included."""
    return [entry.name for entry in client.ls() if entry.status != "stopped"]


# The state and the steps of one install.
# pylint: disable-next=too-many-instance-attributes,too-many-public-methods
class _Install:
    """One install, as the worker carries it out."""

    def __init__(self, ctx: contract.Context, record: contract.JobRecord) -> None:
        self.ctx = ctx
        self.record = record
        self.project = record["project"]
        self.sandbox = contract.sandbox_name(self.project)
        self.name = contract.helper_name(
            self.project, contract.SandboxKind.INSTALL, secrets.token_hex(4)
        )
        self.limits = state.load_limits()
        self.client = sbx.Sbx(self.limits)
        started = record["started_awake"] or contract.clock().awake()
        self.deadline = contract.Deadline(started + record["timeout_s"])
        self.guard: watchdog.Guard | None = None
        self.unconfirmed = False  # ``sbx create`` may still make the sandbox
        self.stage = ""
        self.staged = self.replacing = False

    # --- What ends it from outside -----------------------------------------

    def check(self) -> None:
        """Raise if the install has to end now."""
        found = watchdog.verdict(self.project, self.record["id"])
        if found:
            raise found
        path = contract.paths().job(self.project, self.record["id"])
        if self.record.get("stopped") or any(
            jobrecords.side_file(path, suffix).exists()
            for suffix in (".cancel", ".lost")
        ):
            raise _temporary(
                "The install was ended before it was finished.",
                _again(self.project, self.ctx.args),
            )
        if self.deadline.expired():
            self._await_stop()
            raise contract.CabinError(
                contract.Exit.TIMEOUT,
                "The install reached its deadline.",
                next=_again(self.project, self.ctx.args),
            )
        if self.guard and not self.guard.alive():
            raise _temporary(
                "The watchdog of the install sandbox ended.",
                _again(self.project, self.ctx.args),
            )

    def _await_stop(self) -> None:
        """Let the worker see that the deadline has passed."""
        patience = contract.Deadline.after(_GRACE_S)
        while not (self.record.get("stopped") or patience.expired()):
            contract.clock().sleep(jobrecords.POLL_S)

    def left(self) -> int:
        """Return the time limit for one command."""
        return int(self.deadline.remaining()) + _GRACE_S

    def run(
        self,
        sandbox: str,
        argv: Sequence[str],
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> sbx.Completed:
        """Run a command in one of the two sandboxes, unless the install ended."""
        self.check()
        try:
            done = execute.run_inside(
                self.ctx, sandbox, argv, self.left(), stdin=stdin, stdout=stdout
            )
        except contract.CabinError as error:
            self.check()  # a deleted sandbox or a stop explains it
            if sandbox == self.name and error.code is contract.Exit.CUT_OFF:
                raise _temporary(
                    "sbx failed while the install ran; the packages are unchanged.",
                    _again(self.project, self.ctx.args),
                ) from error
            raise
        self.check()
        if done.timed_out:
            raise contract.CabinError(
                contract.Exit.TIMEOUT,
                "The install reached its deadline.",
                next=_again(self.project, self.ctx.args),
                data=execute.output(done),
            )
        return done

    def script(self, sandbox: str, script: str, argument: str, limit: int) -> bytes:
        """Run a script and return all that it printed."""
        with tempfile.TemporaryFile() as held:
            into = cast(BinaryIO, sbx.Capped(held, limit))
            done = self.run(
                sandbox, ["python3", "-I", "-c", script, argument], stdout=into
            )
            execute.require_success(
                done, execute.look(self.project), execute.look(self.project)
            )
            held.seek(0)
            return held.read()

    def send(self, sandbox: str, files: Mapping[str, bytes]) -> None:
        """Write new files into a sandbox."""
        listed = [
            {"path": path, "data": base64.b64encode(data).decode()}
            for path, data in sorted(files.items())
        ]
        with tempfile.TemporaryFile() as given:
            given.write(json.dumps(listed).encode())
            given.seek(0)
            done = self.run(sandbox, ["python3", "-I", "-c", _WRITE], stdin=given)
        execute.require_success(
            done, execute.look(self.project), execute.look(self.project)
        )

    # --- The dependency files ----------------------------------------------

    def export(self) -> dict[str, bytes]:
        """Copy the dependency files out, following what they name."""
        files: dict[str, bytes] = {}
        asked: set[str] = set()
        wanted = _Wanted(dict(_ROOT_FILES), {})
        for _ in range(_ROUNDS):
            if not (wanted.files or wanted.patterns):
                return files
            request = {
                "paths": sorted(wanted.files),
                "globs": sorted(wanted.patterns),
            }
            output = self.script(
                self.sandbox,
                _EXPORT,
                json.dumps(request),
                self.limits.job_output_max_bytes,
            )
            found = _exported(output, request["paths"], request["globs"])
            asked.update(wanted.files, wanted.patterns)
            more = _Wanted({}, {})
            for path, data in found.items():
                if path in files:
                    continue
                files[path] = data
                role = wanted.files.get(path) or _MANIFESTS.get(
                    posixpath.basename(path), "plain"
                )
                # uv reads no requirements file: what one names is not copied.
                if role == "requirements" and ("uv.lock" in {*found, *files}):
                    role = "plain"
                named = _named_by(path, role, data, self.project)
                more.files.update(named.files)
                more.patterns.update(named.patterns)
            wanted = _Wanted(
                {p: r for p, r in more.files.items() if p not in asked | set(files)},
                {p: r for p, r in more.patterns.items() if p not in asked},
            )
        raise _unacceptable("A chain of local packages that does not end")

    # --- The install sandbox ------------------------------------------------

    def make_sandbox(self, operation: operations.Operation) -> None:
        """Start the watchdog, then create the install sandbox."""
        operation.note(install=self.name, job=self.record["id"])
        operations.keep_name(self.ctx, self.name)
        self.guard = watchdog.start(
            self.project, self.name, self.record["id"], self.deadline
        )
        self.check()  # the watchdog has looked at the policy
        operation.step("create")
        self.guard.creating()
        self.unconfirmed = True
        create.create_sandbox(
            self.ctx, self.name, self.project, contract.SandboxKind.INSTALL
        )
        self.guard.created()
        self.unconfirmed = False

    def add_rules(self, plan: _Plan) -> None:
        """Allow reading the registries and nothing else; block kit rules."""
        hosts = {host for name in plan.managers for host in _registries(name)}
        for host in sorted(hosts):
            self.check()
            self.client.allow_registry(self.name, host)
            self.ctx.did_change()
        for rule in self.client.policy_rules(self.name, source="kit"):
            provenance = rule.get("provenance") or {}
            if (
                rule["decision"] != "allow"
                or str(rule["resource_type"]).startswith("filesystem:")
                or provenance.get("created_via") in ("added", "default")
            ):
                continue
            for resource in rule["resources"]:
                if resource in defaults.REGISTRY_HOSTS:
                    raise _refused(
                        f"A kit rule allows more of {resource} than reading it."
                    )
                self.client.deny_rule(self.name, resource)
        blocked = [
            finding
            for finding in defaults.sandbox_findings(self.ctx, self.name, install=True)
            if finding.effect is contract.Effect.BLOCKED
        ]
        if blocked:
            raise _refused(blocked[0].message)

    def pause(self, seconds: float) -> None:
        """Wait before another try, unless the install ends."""
        end = contract.Deadline.after(seconds)
        while not end.expired():
            self.check()
            contract.clock().sleep(min(jobrecords.POLL_S, end.remaining()))

    def tool(self, argv: Sequence[str]) -> None:
        """Run a package tool; after a network error, up to three times more."""
        attempt = 1
        while True:
            done = self.run(self.name, argv)
            if not done.exit_code:
                return
            text = (done.stderr + done.stdout).decode("utf-8", "replace")
            # The same errors as while versions are chosen (cabin1.lockfile).
            # pylint: disable-next=protected-access
            network = bool(lockfile._NETWORK.search(text))
            if not network or attempt == _ATTEMPTS:
                raise self.failure(argv, done, network)
            self.pause(self.limits.sbx_retry_wait_s * 2 ** (attempt - 1))
            attempt += 1

    def failure(
        self, argv: Sequence[str], done: sbx.Completed, network: bool
    ) -> contract.CabinError:
        """Say why a package tool failed."""
        data = {**execute.output(done), "command_exit_code": done.exit_code}
        if network:
            return _temporary(
                "The package registry could not be reached; the previous packages "
                "are unchanged.",
                _again(self.project, self.ctx.args),
                **data,
            )
        said = done.stderr + done.stdout
        tool = "pip" if "pip" in argv else argv[0]
        message = f"{tool} failed with exit code {done.exit_code}."
        next_ = execute.look(self.project)
        if _MISMATCH.search(said.decode("utf-8", "replace")):
            message = "The lockfile does not match the manifest."
            next_ = _with_new_lockfile(self.project)
        else:
            message = execute.disk_full(self.client, self.name, said) or message
        return contract.CabinError(
            contract.Exit.COMMAND_FAILED,
            f"{message} The previous packages are unchanged.",
            next=next_,
            data=data,
        )

    def install_packages(
        self, plan: _Plan, files: Mapping[str, bytes]
    ) -> tuple[dict[str, bytes], dict[str, dict[str, list[str]]]]:
        """Choose versions if asked to, then install.

        Return the lockfiles that changed and the versions that did.
        """
        changed: dict[str, bytes] = {}
        versions = {}
        for manager in plan.managers:
            if manager in plan.update:
                lockfile.resolve(
                    self.ctx,
                    self.name,
                    manager,
                    upgrade=plan.upgrade,
                    timeout_s=self.left(),
                )
                self.check()
                name = _lockfile(manager, files)
                new = self.read(name)
                versions[manager] = lockfile.changes(manager, files.get(name), new)
                if new != files.get(name):
                    changed[name] = new
            for argv in _COMMANDS[manager]:
                self.tool(argv)
        return changed, versions

    def read(self, name: str) -> bytes:
        """Return a file of the install sandbox."""
        script = "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())"
        return self.script(self.name, script, name, self.limits.job_output_max_bytes)

    # --- The packages -------------------------------------------------------

    def folders(self, plan: _Plan, files: Mapping[str, bytes]) -> list[str]:
        """Return the package folders that the install sandbox made."""
        wanted = [".venv"] if {"uv", "pip"} & set(plan.managers) else []
        if "npm" in plan.managers:
            wanted += sorted(
                posixpath.join(posixpath.dirname(path), "node_modules")
                for path in files
                if posixpath.basename(path) == "package.json"
            )
        output = self.script(
            self.name, _WHICH, json.dumps(wanted), self.limits.job_output_max_bytes
        )
        try:
            found = json.loads(output or b"[]")
            return [name for name in wanted if name in found]
        except (ValueError, TypeError, RecursionError) as error:
            raise _unacceptable("The list of package folders") from error

    def pack(
        self,
        folders: Sequence[str],
        write_end: int,
        limit: int,
        packed: list[sbx.Completed | BaseException],
    ) -> None:
        """Send the package folders out of the install sandbox into a pipe."""
        try:
            with open(write_end, "wb") as out:
                into = cast(BinaryIO, sbx.Capped(out, limit))
                argv = ["python3", "-I", "-c", _PACK, *folders]
                packed.append(
                    execute.run_inside(
                        self.ctx, self.name, argv, self.left(), stdout=into
                    )
                )
        except BaseException as error:  # pylint: disable=broad-exception-caught
            packed.append(error)  # raised in the thread of the install

    def stream(self, folders: Sequence[str], disk_gib: int) -> None:
        """Move the package folders into the stage in the project sandbox.

        The stream goes from one sandbox to the other; the host only passes it
        on, up to the size of the project's disk.
        """
        limit = disk_gib * GIB
        spec = json.dumps({"stage": self.stage, "folders": list(folders)})
        read_end, write_end = os.pipe()
        packed: list[sbx.Completed | BaseException] = []

        thread = threading.Thread(
            target=self.pack, args=(folders, write_end, limit, packed), daemon=True
        )
        try:
            with open(read_end, "rb", buffering=0) as source:
                thread.start()
                unpacked = self.run(
                    self.sandbox,
                    ["python3", "-I", "-c", _UNPACK, spec],
                    stdin=cast(BinaryIO, source),
                )
        finally:
            if thread.ident:  # the reading end is closed: it cannot stay blocked
                thread.join()
        self.check()
        sent = packed[-1]
        if isinstance(sent, sbx.TooMuch):
            raise _refused(
                f"The packages are larger than the {disk_gib} GiB disk of the "
                "project sandbox."
            )
        for done in (unpacked, sent):
            if isinstance(done, BaseException):
                continue
            if done.exit_code or done.timed_out:
                said = done.stderr
                message = execute.disk_full(self.client, self.sandbox, said)
                raise contract.CabinError(
                    contract.Exit.COMMAND_FAILED,
                    f"{message or 'The packages could not be transferred.'} The "
                    "previous packages are unchanged.",
                    next=execute.look(self.project),
                    data=execute.output(done),
                )
        if isinstance(sent, BaseException):
            raise sent

    # --- Cleaning up --------------------------------------------------------

    def delete_sandbox(self) -> None:
        """Delete the install sandbox, if one was made; end its watchdog."""
        if self.guard is None:
            return
        try:
            problem = watchdog.discard(
                self.ctx, self.client, self.name, made=not self.unconfirmed
            )
        except contract.CabinError as error:
            problem = (
                f"Install sandbox {self.name} was not deleted: {error.message} It is "
                "never started again, and a later command deletes it."
            )
        finally:
            self.guard.end()  # it goes on trying, also without the worker
            self.guard = None
        if problem:
            self.ctx.warn(problem)

    def clean_up(self) -> bool:
        """Remove what a failed install made; False if recovery is still needed."""
        self.delete_sandbox()
        if self.replacing:
            return False
        if not self.staged:
            return True
        if self.record.get("stopped"):
            return False  # a command would start the sandbox again
        try:
            done = execute.run_inside(
                self.ctx,
                self.sandbox,
                ["rm", "-rf", "--", self.stage],
                self.limits.stop_timeout_s,
            )
            execute.require_success(
                done, execute.look(self.project), execute.look(self.project)
            )
        except contract.CabinError as error:
            self.ctx.warn(f"The unfinished install files stay: {error.message}")
            return False
        return True

    # --- The whole ----------------------------------------------------------

    def install(self, operation: operations.Operation) -> dict[str, Any]:
        """Everything up to the replaced packages."""
        operation.step("export")
        self.check()
        recovery.start_checked(self.ctx, self.project, False)
        files = self.export()
        scan.require_clean(sorted(files.items()))
        plan = _plan(files, self.ctx.args, self.ctx)
        result: dict[str, Any] = {
            "managers": list(plan.managers),
            "folders": [],
            "lockfiles": [],
            "versions": {},
        }
        if not plan.managers:
            for name in STEPS[1:-1]:  # without "export" and "build"
                self.ctx.step(name)  # each step is reached also here
            self.ctx.warn(
                "The project has no dependency files; there is nothing to install."
            )
            return result
        record = state.load_project(self.project, self.ctx.warnings)
        assert record is not None  # nosec B101  # the worker has loaded it
        self.make_sandbox(operation)
        operation.step("rules")
        self.add_rules(plan)
        operation.step("copy")
        self.send(self.name, files)
        operation.step("install")
        changed, result["versions"] = self.install_packages(plan, files)
        operation.step("stream")
        result["folders"] = self.folders(plan, files)
        self.stage = f"../.cabin1-install-{operation.id}"
        operation.note(stage=self.stage)
        self.staged = True
        self.stream(result["folders"], record["disk_gib"])
        if changed:
            self.send(
                self.sandbox,
                {f"{self.stage}/{name}": data for name, data in changed.items()},
            )
        result["lockfiles"] = sorted(changed)
        operation.step("delete")
        self.delete_sandbox()
        operation.step("replace")
        self.check()
        self.replacing = True
        packages.replace(
            self.ctx,
            operation,
            self.project,
            self.stage,
            result["folders"],
            result["lockfiles"],
        )
        return result

    def with_record(self) -> dict[str, Any]:
        """Install under an operation record, which stays if work is left."""
        record = state.load_project(self.project, self.ctx.warnings)
        sandbox_id = record["sandbox_id"] if record else None
        failure = None
        result: dict[str, Any] = {}
        with operations.operation(
            self.ctx, self.project, self.sandbox, sandbox_id
        ) as operation:
            try:
                result = self.install(operation)
            except contract.CabinError as error:
                if not self.clean_up():
                    raise
                failure = error
            finally:
                self.delete_sandbox()
        if failure:
            raise failure
        return result

    def finish(self, result: dict[str, Any]) -> None:
        """Build the project's own packages offline and record the install."""
        if result["managers"]:
            found = state.load_project(self.project, self.ctx.warnings)
            if found:
                found["last_install"] = contract.timestamp()
                state.save_project(found)
        self.ctx.step("build")
        self.check()
        result["local_packages"] = {
            manager: packages.build_local(self.ctx, self.project, manager)
            for manager in result["managers"]
        }

    def stop_project(self) -> None:
        """Leave the project sandbox stopped."""
        try:
            if not recovery.stop_sandbox(self.ctx, self.sandbox):
                self.ctx.warn(contract.stuck(self.sandbox).message)
        except contract.CabinError as error:
            self.ctx.warn(error.message)  # the result of the install stands

    def audit(self, code: contract.Exit, detail: Mapping[str, Any]) -> None:
        """Write the line of the audit log."""
        state.audit("install", self.project, code, self.ctx.changed, detail)

    def carry_out(self) -> dict[str, Any]:
        """Reserve two places, install and leave the project stopped."""
        wait = self.ctx.args.get("wait")
        with locks.places(
            [self.sandbox, self.name],
            self.limits.max_running,
            lambda: _running(self.client),
            self.limits.lock_wait_s if wait is None else wait,
        ):
            try:
                result = self.with_record()
                self.finish(result)
            except contract.CabinError as error:
                self.audit(error.code, {"message": error.message})
                raise
            finally:
                self.stop_project()
        keys = ("managers", "lockfiles", "versions")
        self.audit(contract.Exit.OK, {key: result[key] for key in keys})
        return result


def _task(ctx: contract.Context, record: contract.JobRecord) -> int:
    record["data"]["result"] = _Install(ctx, record).carry_out()
    return 0


# --- The command --------------------------------------------------------------


def _ended(ctx: contract.Context, record: contract.JobRecord) -> dict[str, Any]:
    """Return the result of the job, or raise why there is none."""
    project, job_id = record["project"], record["id"]
    data = record["data"]
    ctx.warnings.extend(data.get("warnings", []))
    verdict = watchdog.verdict(project, job_id)
    if verdict:
        watchdog.forget_verdict(project, job_id)
    found = record["state"]
    if found == contract.JobState.SUCCEEDED.value:
        return {"project": project, "job": job_id, **data["result"]}
    if verdict:
        raise verdict
    again = _again(project, ctx.args)
    if found == contract.JobState.RUNNING.value:
        raise _temporary(
            "The install is still running.",
            f"cabin1 job --project {project} --id {job_id} --wait 90 --json",
        )
    if found == contract.JobState.TIMED_OUT.value:
        raise contract.CabinError(
            contract.Exit.TIMEOUT, "The install reached its deadline.", next=again
        )
    if found == contract.JobState.CANCELLED.value:
        raise _temporary("The install was cancelled.", again)
    if found == contract.JobState.LOST.value:
        raise _temporary(f"The install was lost. {record['message']}", again)
    if data.get("error"):
        # The error as the worker recorded it, as for every other job.
        # pylint: disable-next=protected-access
        raise worker._from_data(data["error"])
    raise contract.CabinError(
        contract.Exit.ERROR,
        f"The install failed. {record['message']}",
        next=f"cabin1 repair --project {project} --json",
    )


def _install(ctx: contract.Context) -> dict[str, Any]:
    project = ctx.args["project"]
    if project not in state.list_projects():  # before anything is made for it
        raise contract.CabinError(
            contract.Exit.NOT_FOUND,
            f"There is no project {project}.",
            next="cabin1 status --json",
        )
    limits = state.load_limits()
    # The same test as before a sandbox is created (design section 10).
    # pylint: disable-next=protected-access
    create._check_disk(limits)
    started = worker.start(
        ctx,
        project,
        contract.JobKind.INSTALL,
        timeout_s=limits.job_timeout_s,
        task=_TASK,
    )
    # The worker ends the job at its deadline and then needs a while to stop.
    margin = limits.job_timeout_s + 3 * limits.stop_timeout_s
    record = worker.wait(project, started["id"], margin, ctx.warnings)
    return _ended(ctx, record)


def _recover(ctx: contract.Context, operation: contract.OperationRecord) -> list[str]:
    """Settle an interrupted install (design sections 8 and 11)."""
    ctx.step("recover")
    project = operation["project"]
    client = sbx.Sbx(state.load_limits())
    done = []
    name = operation["data"].get("install")
    if (
        isinstance(name, str)
        and sbx.is_install_name(name)
        and contract.project_of(name) == project
    ):
        there = operations.sandbox_entry(client, name) is not None
        problem = watchdog.discard(ctx, client, name)
        if problem:
            done.append(problem)
        elif there:
            done.append(f"Leftover install sandbox {name} was deleted.")
    if operation["data"].get("stage"):
        ctx.step("restore")
        done += _restore(ctx, client, operation)
    return done


def _restore(
    ctx: contract.Context, client: sbx.Sbx, operation: contract.OperationRecord
) -> list[str]:
    """Keep or undo the replaced packages and delete the stage."""
    project = operation["project"]
    name = contract.sandbox_name(project)
    limits = state.load_limits()
    with locks.places(
        [name], limits.max_running, lambda: _running(client), limits.lock_wait_s
    ):
        entry = operations.sandbox_entry(client, name)
        same = entry is not None and entry.id == operation["sandbox_id"]
        if same and not operations.replaced_sandbox(ctx, name):
            recovery.start_checked(ctx, project, False)
        try:
            return packages.recover(ctx, operation)
        finally:
            if same and not recovery.stop_sandbox(ctx, name):
                ctx.warn(contract.stuck(name).message)


def _check_args(args: Mapping[str, Any]) -> str | None:
    name = args.get("upgrade")
    if name is None or (not name.startswith("-") and _PACKAGE_NAME.fullmatch(name)):
        return None
    return f"{name!r} is not the name of a package."


COMMANDS = (
    contract.Command(
        name="install",
        handler=_install,
        lock=contract.Lock.EXCLUSIVE,
        steps=STEPS,
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--update-lockfile", contract.Kind.SWITCH),
            contract.Option("--upgrade"),
        ),
        example=("--project", "t-1"),
        needs_project=True,
        uses_sandbox=True,
        check=_check_args,
        recover=_recover,
        recovery_steps=("recover", "restore", *packages.RECOVERY_STEPS),
    ),
)
TASKS = {_TASK: _task}
