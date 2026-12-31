"""Choosing versions and comparing lockfiles (unit D6, design section 8, D-18).

The interfaces that ``install`` (unit D5) calls. ``manager`` is uv, npm or pip.
The install sandbox runs what chooses versions; what it says and writes is
untrusted and checked here.
"""

# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import json
import re
import tempfile
import tomllib
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any, BinaryIO, cast

from cabin1 import contract, execute, sbx, state

# The release-age cooldown (D-4).
COOLDOWN_DAYS = 3
# The first npm that takes the age in days; older ones take a date.
_NPM_MIN_AGE = (11, 10)
# One try and up to three more after a network error (design section 8).
_ATTEMPTS = 4
_LOCKFILE_BYTES = 64 * 1024 * 1024
_NETWORK = re.compile(
    r"error sending request|failed to fetch|dns error|operation timed out"
    r"|connection (?:reset|refused|closed|timed out)|HTTP status server error"
    r"|\bE(?:CONNRESET|CONNREFUSED|CONNABORTED|TIMEDOUT|SOCKETTIMEDOUT|AI_AGAIN"
    r"|NOTFOUND|NETUNREACH|HOSTUNREACH|5\d\d)\b"
    r"|network request (?:to \S+ )?failed|network timeout",
    re.IGNORECASE,
)
# What ``--upgrade`` may name: a package, never an option, a version or a URL.
_NAMES = {
    "uv": re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,212}[A-Za-z0-9])?"),
    "npm": re.compile(
        r"(?=.{1,214}\Z)(?:@[A-Za-z0-9~-][A-Za-z0-9._~-]*/)?"
        r"[A-Za-z0-9~-][A-Za-z0-9._~-]*"
    ),
}
_NPM_FLAGS = ("--package-lock-only", "--ignore-scripts", "--audit=false")
# The lockfile that npm has written.
_NPM_READ = "cat npm-shrinkwrap.json 2>/dev/null || cat package-lock.json"
# What ``changes`` lists is returned and written to the audit log, and comes from
# a sandbox (design 4): the most for one entry and for one of its lists.
_ENTRY_CHARS = 512
_LIST_CHARS = 128 * 1024
# A pinned line of a requirements file.
_PINNED = re.compile(
    r"^[ \t]*([A-Za-z0-9][A-Za-z0-9._-]*)[ \t]*(?:\[[^\]\n]*\][ \t]*)?=="
    r"[ \t]*([^\s;#\\]+)",
    re.MULTILINE,
)
_Versions = dict[str, set[str]]


def _normal(name: str) -> str:
    """Return the form in which Python package names are the same."""
    return re.sub(r"[-_.]+", "-", name).lower()


# --- Choosing versions --------------------------------------------------------


class _Install:
    """Commands in the install sandbox, within one time limit."""

    def __init__(self, ctx: contract.Context, sandbox: str, timeout_s: int) -> None:
        self.ctx = ctx
        self.sandbox = sandbox
        self.deadline = contract.Deadline.after(timeout_s)
        project = contract.project_of(sandbox)
        self.next = execute.look(project) if project else contract.ASK_OWNER

    def _once(
        self, argv: Sequence[str], stdout: BinaryIO | None = None
    ) -> sbx.Completed:
        left = int(self.deadline.remaining())
        done = None
        if left > 0:
            done = execute.run_inside(self.ctx, self.sandbox, argv, left, stdout=stdout)
        if done is None or done.timed_out:
            raise contract.CabinError(
                contract.Exit.TIMEOUT,
                "Choosing versions reached the time limit of the install.",
                next=self.next,
                data=execute.output(done) if done else None,
            )
        return done

    def run(self, argv: Sequence[str]) -> sbx.Completed:
        """Run a command that may use a registry; network errors are retried."""
        wait = state.load_limits().sbx_retry_wait_s
        tries = 0
        while True:
            done = self._once(argv)
            if not done.exit_code:
                return done
            tries += 1
            output = {**execute.output(done), "command_exit_code": done.exit_code}
            if not _NETWORK.search(output["stderr"]):
                raise contract.CabinError(
                    contract.Exit.COMMAND_FAILED,
                    f"{argv[0]} could not choose versions (exit code "
                    f"{done.exit_code}); nothing was changed.",
                    next=self.next,
                    data=output,
                )
            if tries == _ATTEMPTS:
                raise contract.CabinError(
                    contract.Exit.TEMPORARY,
                    "The package registry could not be reached.",
                    next=self.next,
                    retryable=True,
                    retry_after_s=60,
                    data=output,
                )
            pause = wait * 2 ** (tries - 1)
            contract.clock().sleep(min(pause, max(self.deadline.remaining(), 0)))

    def read(self, argv: Sequence[str]) -> bytes:
        """Return a file of the install sandbox that ``argv`` prints."""
        with tempfile.TemporaryFile() as held:
            into = sbx.Capped(held, _LOCKFILE_BYTES)
            done = self._once(argv, cast(BinaryIO, into))
            execute.require_success(done, self.next, self.next)
            held.seek(0)
            return held.read()


def _cutoff() -> str:
    """Return the newest publish date that the cooldown allows."""
    moment = contract.clock().now() - COOLDOWN_DAYS * 24 * 3600
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


def _has_date(lock: bytes, cutoff: str) -> bool:
    """Tell whether ``uv.lock`` may still record the cooldown date."""
    try:
        options = tomllib.loads(lock.decode("utf-8")).get("options", {})
        found = options.get("exclude-newer")
        if found is None:
            return False
        return datetime.fromisoformat(str(found)) == datetime.fromisoformat(cutoff)
    except (ValueError, TypeError, AttributeError, RecursionError):
        return True  # what cannot be told is not accepted


def _uv(install: _Install, upgrade: str | None) -> bytes:
    """Lock with the cooldown date, then once more without it."""
    cutoff = _cutoff()
    dated_run = ["uv", "lock", "--exclude-newer", cutoff]
    if upgrade:
        dated_run += ["--upgrade-package", upgrade]
    install.run(dated_run)
    dated = install.read(["cat", "uv.lock"])
    before = _versions("uv", dated, "new")
    install.run(["uv", "lock"])
    final = install.read(["cat", "uv.lock"])
    if _versions("uv", final, "new") != before or _has_date(final, cutoff):
        raise _refused(
            "Removing the cooldown date from uv.lock did not keep every version, or "
            "did not remove the date; nothing was changed."
        )
    return final


def _npm(install: _Install, upgrade: str | None) -> bytes:
    """Write only the lockfile, with the cooldown as this npm takes it."""
    said = install.run(["npm", "--version"]).stdout.decode("utf-8", "replace")
    version = re.fullmatch(r"\s*(\d{1,4})\.(\d{1,4})\.\d{1,4}\S*\s*", said)
    if not version:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            "The version of npm in the install sandbox is not known, so the "
            "release-age cooldown cannot be set.",
            next=contract.ASK_OWNER,
        )
    if (int(version[1]), int(version[2])) >= _NPM_MIN_AGE:
        age = f"--min-release-age={COOLDOWN_DAYS}"
    else:
        age = f"--before={_cutoff()}"
    install.run(["npm", "install", *_NPM_FLAGS, age])
    if upgrade:
        install.run(["npm", "update", upgrade, *_NPM_FLAGS, age])
    return install.read(["sh", "-c", _NPM_READ])


def resolve(
    ctx: contract.Context,
    sandbox: str,
    manager: str,
    *,
    upgrade: str | None,
    timeout_s: int,
) -> None:
    """Choose versions and write the lockfile in the install sandbox.

    The dependency files are already there, at their project paths below the
    working directory. The release-age cooldown applies (D-4), and uv's date is
    removed again. ``upgrade`` names one package to move to a newer version.
    """
    if manager == "pip":
        project = contract.project_of(sandbox)
        raise contract.CabinError(
            contract.Exit.INVALID,
            "cabin1 does not choose versions for pip requirements files.",
            next=f"cabin1 install --project {project}",
        )
    chooser: Callable[[_Install, str | None], bytes] = {"uv": _uv, "npm": _npm}[manager]
    if upgrade is not None and (
        upgrade.startswith("-") or not _NAMES[manager].fullmatch(upgrade)
    ):
        raise contract.CabinError(
            contract.Exit.INVALID,
            f"{upgrade!r} is not the name of a package.",
            next=contract.ASK_OWNER,
        )
    lock = chooser(_Install(ctx, sandbox, timeout_s), upgrade)
    if upgrade is not None:
        wanted = _normal(upgrade) if manager == "uv" else upgrade
        if wanted not in _versions(manager, lock, "new"):
            ctx.warn(
                f"{upgrade} is not in the {manager} lockfile, so {manager} did not "
                "upgrade it."
            )


# --- Comparing lockfiles ------------------------------------------------------


def _uv_packages(data: str) -> list[tuple[Any, Any]]:
    found = []
    for package in tomllib.loads(data).get("package", []):
        # The project's own packages come from folders, not from a registry.
        if {"editable", "virtual", "directory"} & set(package.get("source", {})):
            continue
        if "version" in package:
            found.append((_normal(package["name"]), package["version"]))
    return found


def _npm_packages(data: str) -> list[tuple[Any, Any]]:
    lock = json.loads(data)
    if not isinstance(lock, dict):
        raise ValueError("not an object")
    found = []
    if "packages" in lock:
        for path, entry in lock["packages"].items():
            # Keys without node_modules are the project and its workspaces.
            if "node_modules" not in path.split("/") or entry.get("link"):
                continue
            name = entry.get("name") or path.rpartition("node_modules/")[2]
            if "version" in entry:
                found.append((name, entry["version"]))
        return found
    waiting = [lock.get("dependencies", {})]  # the first lockfile format
    while waiting:
        for name, entry in waiting.pop().items():
            found.append((name, entry["version"]))
            waiting.append(entry.get("dependencies", {}))
    return found


def _pip_packages(data: str) -> list[tuple[Any, Any]]:
    return [(_normal(name), version) for name, version in _PINNED.findall(data)]


_PARSERS = {"uv": _uv_packages, "npm": _npm_packages, "pip": _pip_packages}


def _versions(manager: str, data: bytes, which: str) -> _Versions:
    """Return the versions of each package of a lockfile."""
    parse = _PARSERS[manager]
    try:
        found: _Versions = {}
        for name, version in parse(data.decode("utf-8")):
            if not isinstance(name, str) or not isinstance(version, str):
                raise ValueError("not a name and a version")
            found.setdefault(name, set()).add(version)
        return found
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
        # The old file is the project's; the new one comes from a sandbox.
        old = which == "old"
        raise contract.CabinError(
            contract.Exit.INVALID if old else contract.Exit.REFUSED,
            f"The {which} {manager} lockfile cannot be read.",
            next=contract.ASK_OWNER,
        ) from error


def _listed(versions: _Versions, name: str) -> str:
    return ", ".join(sorted(versions[name]))


def _capped(entries: list[str]) -> list[str]:
    """Cut long entries and a long list; its last line says what is left out."""
    shown: list[str] = []
    size = 0
    for entry in entries:
        if len(entry) > _ENTRY_CHARS:
            entry = entry[:_ENTRY_CHARS] + "..."
        size += len(entry)
        if size > _LIST_CHARS:
            shown.append(f"{len(entries) - len(shown)} more are not listed")
            break
        shown.append(entry)
    return shown


def locked_names(manager: str, data: bytes) -> set[str]:
    """Return the names of all packages of a lockfile."""
    return set(_versions(manager, data, "new"))


def changes(manager: str, old: bytes | None, new: bytes) -> dict[str, list[str]]:
    """Return the versions under ``added``, ``changed`` and ``removed``.

    A list that is too long for a result is cut and says so.
    """
    before = {} if old is None else _versions(manager, old, "old")
    after = _versions(manager, new, "new")
    added = [f"{n} {_listed(after, n)}" for n in sorted(set(after) - set(before))]
    changed = [
        f"{n} {_listed(before, n)} -> {_listed(after, n)}"
        for n in sorted(set(before) & set(after))
        if before[n] != after[n]
    ]
    removed = [f"{n} {_listed(before, n)}" for n in sorted(set(before) - set(after))]
    return {
        "added": _capped(added),
        "changed": _capped(changed),
        "removed": _capped(removed),
    }
