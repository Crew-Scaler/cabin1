"""Tests of choosing versions and comparing lockfiles (unit D6, design 8, D-18).

``Sbx.run`` is replaced by one that answers as ``uv`` and ``npm`` would, in a
folder that stands for the install sandbox. ``cat`` and ``sh`` run for real.
"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404  # reads files of the folder
import tempfile
import time
import unittest
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from test_execute import PROJECT, SANDBOX, Host

from cabin1 import contract, lockfile, sbx

INSTALL = f"{SANDBOX}.install-abc123"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp()
CUTOFF = "2026-12-27T12:00:00Z"  # three days earlier (D-4)
_NPM_FLAGS = ["--package-lock-only", "--ignore-scripts", "--audit=false"]


def uv_lock(versions: dict[str, str], cutoff: str | None = None) -> str:
    """Return a ``uv.lock`` with these registry packages."""
    text = "version = 1\n"
    if cutoff:
        text += f'[options]\nexclude-newer = "{cutoff}"\n'
    text += '[[package]]\nname = "demo"\nversion = "0.1.0"\n'
    text += 'source = { virtual = "." }\n'
    for name, version in versions.items():
        text += f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
        text += 'source = { registry = "https://pypi.org/simple" }\n'
    return text


def npm_lock(entries: dict[str, str]) -> bytes:
    """Return a ``package-lock.json``: path in the tree to version."""
    packages: dict[str, Any] = {"": {"name": "demo", "version": "1.0.0"}}
    packages |= {path: {"version": version} for path, version in entries.items()}
    return json.dumps({"lockfileVersion": 3, "packages": packages}).encode()


class _Clock(contract.Clock):
    def __init__(self) -> None:
        self.waits: list[float] = []

    def now(self) -> float:
        return NOW

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)


# pylint: disable-next=too-many-instance-attributes  # what the tools answer
class Resolver(Host):
    """An install sandbox with a scripted ``uv`` and ``npm``."""

    def setUp(self) -> None:
        super().setUp()
        self.box = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.box)
        self.calls: list[list[str]] = []
        self.failures: list[sbx.Completed] = []  # answers of the next tool calls
        self.versions = {"six": "1.17.0"}
        self.undated: dict[str, str] | None = None
        self.keeps_date = False
        self.dated_text: str | None = None  # what the dated run writes instead
        self.npm_version = "11.12.0"
        self.clock = _Clock()
        listed = [sbx.SandboxInfo(INSTALL, "i", "running", "")]
        for owner, name, value in (
            (sbx.Sbx, "run", lambda _, *a, **k: self.local_run(*a, **k)),
            (sbx.Sbx, "ls", lambda _: listed),
            (contract, "CLOCK", self.clock),
        ):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def local_run(
        self,
        name: str,
        argv: Sequence[str],
        *,
        timeout_s: float,
        stdin: Any = None,
        stdout: Any = None,
    ) -> sbx.Completed:
        """Answer what would run in the sandbox."""
        self.assertEqual((name, argv[0]), (INSTALL, "timeout"))
        self.assertGreater(timeout_s, float(argv[2]))
        self.assertIsNone(stdin)
        inner = list(argv[3:])
        if inner[0] in ("cat", "sh"):
            done = subprocess.run(  # nosec B603  # reading two files
                inner, cwd=self.box, capture_output=True, timeout=60, check=False
            )
            if stdout is None:
                return sbx.Completed(done.returncode, done.stdout, done.stderr)
            stdout.write(done.stdout)
            return sbx.Completed(done.returncode, b"", done.stderr)
        self.calls.append(inner)
        if inner == ["npm", "--version"]:
            return sbx.Completed(0, f"{self.npm_version}\n".encode())
        if self.failures:
            return self.failures.pop(0)
        if inner[0] == "uv":
            cutoff = None
            versions = self.versions
            if "--exclude-newer" in inner:
                cutoff = inner[inner.index("--exclude-newer") + 1]
            else:
                versions = self.undated or versions
                if self.keeps_date:
                    cutoff = CUTOFF
            text = uv_lock(versions, cutoff)
            if cutoff and self.dated_text is not None:
                text = self.dated_text
            (self.box / "uv.lock").write_text(text, "utf-8")
        else:
            lock = npm_lock({"node_modules/left-pad": "1.3.0"})
            (self.box / "package-lock.json").write_bytes(lock)
        return sbx.Completed(0)

    def resolve(
        self, manager: str = "uv", upgrade: str | None = None, timeout_s: int = 600
    ) -> contract.Context:
        """Choose versions in the install sandbox."""
        command = contract.Command(
            name="install",
            handler=lambda _: {},
            lock=contract.Lock.EXCLUSIVE,
            steps=("start",),
            options=(),
            example=(),
        )
        ctx = contract.Context(command, {"project": PROJECT})
        lockfile.resolve(ctx, INSTALL, manager, upgrade=upgrade, timeout_s=timeout_s)
        return ctx

    def refused(self, code: contract.Exit, *args: Any, **options: Any) -> Any:
        """Return the error of a resolution that must fail."""
        with self.assertRaises(contract.CabinError) as caught:
            self.resolve(*args, **options)
        self.assertIs(caught.exception.code, code, caught.exception.message)
        return caught.exception


class UvTest(Resolver):
    """``uv lock`` with the cooldown date, then without it."""

    def test_dated_then_undated(self) -> None:
        """The date is three days back and does not stay in the file."""
        ctx = self.resolve()
        self.assertEqual(
            self.calls, [["uv", "lock", "--exclude-newer", CUTOFF], ["uv", "lock"]]
        )
        self.assertNotIn("exclude-newer", (self.box / "uv.lock").read_text("utf-8"))
        self.assertEqual(ctx.warnings, [])

    def test_upgrade(self) -> None:
        """One package may move, under the same cooldown."""
        ctx = self.resolve(upgrade="Six")
        self.assertEqual(
            self.calls[0],
            ["uv", "lock", "--exclude-newer", CUTOFF, "--upgrade-package", "Six"],
        )
        self.assertEqual(self.calls[1], ["uv", "lock"])
        self.assertEqual(ctx.warnings, [])

    def test_upgrade_of_a_name_that_is_not_locked(self) -> None:
        """uv does nothing for it, which is said."""
        ctx = self.resolve(upgrade="absent")
        (warning,) = ctx.warnings
        self.assertIn("absent", warning)

    def test_the_second_run_changes_a_version(self) -> None:
        """A version that the date did not allow is not accepted."""
        self.undated = {"six": "1.18.0"}
        self.refused(contract.Exit.REFUSED)

    def test_the_date_stays_in_the_file(self) -> None:
        """``uv sync --locked`` would refuse such a file."""
        self.keeps_date = True
        self.refused(contract.Exit.REFUSED)

    def test_a_lockfile_that_cannot_be_read(self) -> None:
        """What the sandbox wrote is refused, also before the second run."""
        for text in ("= no", "options = 1\n"):
            with self.subTest(text=text):
                self.dated_text = text
                self.refused(contract.Exit.REFUSED)

    def test_no_versions_fit(self) -> None:
        """Nothing is tried again, and the message of uv is returned (T-84)."""
        self.failures = [sbx.Completed(1, b"", b"No solution found when resolving")]
        error = self.refused(contract.Exit.COMMAND_FAILED)
        self.assertIn("No solution", error.data["stderr"])
        self.assertEqual(error.next, f"cabin1 exec --project {PROJECT} -- ls -la")
        self.assertEqual(len(self.calls), 1)

    def test_a_network_error_is_retried(self) -> None:
        """Three more tries, with growing waits."""
        fault = sbx.Completed(2, b"", b"error: Failed to fetch: dns error")
        self.failures = [fault] * 3
        self.resolve()
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(len(self.clock.waits), 3)

    def test_the_registry_stays_unreachable(self) -> None:
        """Exit code 10 after the last try."""
        self.failures = [sbx.Completed(2, b"", b"error sending request for url")] * 4
        error = self.refused(contract.Exit.TEMPORARY)
        self.assertTrue(error.retryable)
        self.assertEqual(len(self.calls), 4)

    def test_time_limit(self) -> None:
        """A command that reached its limit is not repeated."""
        self.failures = [sbx.Completed(124, timed_out=True)]
        self.refused(contract.Exit.TIMEOUT)
        self.assertEqual(len(self.calls), 1)


class NpmTest(Resolver):
    """``npm`` writes only the lockfile."""

    def test_min_release_age(self) -> None:
        """npm 11.10 and later take the age in days."""
        for version in ("11.10.0", "11.12.1", "12.0.0"):
            with self.subTest(version=version):
                self.npm_version, self.calls = version, []
                self.resolve("npm")
                self.assertEqual(
                    self.calls[1:],
                    [["npm", "install", *_NPM_FLAGS, "--min-release-age=3"]],
                )

    def test_before(self) -> None:
        """Older npm gets a cutoff date instead."""
        for version in ("11.9.9", "11.6.2", "10.0.0"):
            with self.subTest(version=version):
                self.npm_version, self.calls = version, []
                self.resolve("npm")
                self.assertEqual(
                    self.calls[1:],
                    [["npm", "install", *_NPM_FLAGS, f"--before={CUTOFF}"]],
                )

    def test_upgrade(self) -> None:
        """The manifest is followed first, then one package moves."""
        ctx = self.resolve("npm", upgrade="left-pad")
        age = "--min-release-age=3"
        self.assertEqual(
            self.calls[1:],
            [
                ["npm", "install", *_NPM_FLAGS, age],
                ["npm", "update", "left-pad", *_NPM_FLAGS, age],
            ],
        )
        self.assertEqual(ctx.warnings, [])

    def test_upgrade_of_a_name_that_is_not_locked(self) -> None:
        """It is said, for a scoped name too."""
        ctx = self.resolve("npm", upgrade="@scope/absent")
        (warning,) = ctx.warnings
        self.assertIn("@scope/absent", warning)

    def test_unknown_version_of_npm(self) -> None:
        """Without a version there is no safe way to set the cooldown."""
        self.npm_version = "what"
        self.refused(contract.Exit.PREREQUISITE, "npm")
        self.assertEqual(self.calls, [["npm", "--version"]])

    def test_network_error(self) -> None:
        """An error code of npm counts."""
        self.failures = [sbx.Completed(1, b"", b"npm error code ECONNRESET\n")]
        self.resolve("npm")
        self.assertEqual(len(self.calls), 3)

    def test_no_versions_fit(self) -> None:
        """``ETARGET`` is not a network error."""
        self.failures = [sbx.Completed(1, b"", b"npm error code ETARGET\n")]
        self.refused(contract.Exit.COMMAND_FAILED, "npm")
        self.assertEqual(len(self.calls), 2)


class InputTest(Resolver):
    """What is refused before anything runs."""

    def test_upgrade_names(self) -> None:
        """A name is never read as an option or as something else."""
        for manager, name in (
            ("uv", "--index-url=x"),
            ("uv", ""),
            ("uv", "a b"),
            ("uv", "six==1"),
            ("uv", "@scope/a"),
            ("npm", "-g"),
            ("npm", "a@latest"),
            ("npm", "https://example.org/a.tgz"),
            ("npm", "../a"),
        ):
            with self.subTest(manager=manager, name=name):
                self.refused(contract.Exit.INVALID, manager, upgrade=name)
        self.assertEqual(self.calls, [])

    def test_pip(self) -> None:
        """Versions of pip projects are chosen outside cabin1."""
        error = self.refused(contract.Exit.INVALID, "pip")
        self.assertEqual(error.next, f"cabin1 install --project {PROJECT}")
        self.assertEqual(self.calls, [])


class ChangesTest(unittest.TestCase):
    """The versions that were added, changed and removed."""

    def test_uv(self) -> None:
        """Registry packages by name; the project itself is not listed."""
        old = uv_lock({"a": "1.0", "b": "1.0", "c": "1.0"}).encode()
        new = uv_lock({"a": "1.0", "b": "2.0", "d": "3.0"}).encode()
        self.assertEqual(
            lockfile.changes("uv", old, new),
            {"added": ["d 3.0"], "changed": ["b 1.0 -> 2.0"], "removed": ["c 1.0"]},
        )

    def test_npm(self) -> None:
        """Nested, scoped and aliased packages; not the workspaces and links."""
        old = npm_lock({"node_modules/a": "1.0.0", "node_modules/@s/b": "1.0.0"})
        data = json.loads(
            npm_lock(
                {
                    "node_modules/a": "1.0.0",
                    "packages/w/node_modules/a": "2.0.0",
                    "packages/w": "0.0.1",
                }
            )
        )
        data["packages"]["node_modules/w"] = {"link": True, "resolved": "packages/w"}
        data["packages"]["node_modules/alias"] = {"name": "real", "version": "4.0.0"}
        self.assertEqual(
            lockfile.changes("npm", old, json.dumps(data).encode()),
            {
                "added": ["real 4.0.0"],
                "changed": ["a 1.0.0 -> 1.0.0, 2.0.0"],
                "removed": ["@s/b 1.0.0"],
            },
        )

    def test_npm_old_format(self) -> None:
        """A first version lockfile of the project is read as well."""
        old = {"dependencies": {"a": {"version": "1.0.0", "dependencies": {}}}}
        old["dependencies"]["a"]["dependencies"] = {"b": {"version": "2.0.0"}}
        self.assertEqual(
            lockfile.changes(
                "npm", json.dumps(old).encode(), npm_lock({"node_modules/a": "1.0.0"})
            ),
            {"added": [], "changed": [], "removed": ["b 2.0.0"]},
        )

    def test_pip(self) -> None:
        """Pinned requirements, with hashes and comments."""
        old = b"# made elsewhere\nSix==1.0 \\\n    --hash=sha256:00\n-r other.txt\n"
        new = b'six==1.1 ; python_version > "3"\nrich[x]==2.0  # why\n'
        self.assertEqual(
            lockfile.changes("pip", old, new),
            {"added": ["rich 2.0"], "changed": ["six 1.0 -> 1.1"], "removed": []},
        )

    def test_without_an_old_lockfile(self) -> None:
        """Everything is added."""
        self.assertEqual(
            lockfile.changes("uv", None, uv_lock({"a": "1"}).encode())["added"],
            ["a 1"],
        )

    def test_long_versions_are_cut(self) -> None:
        """A sandbox cannot fill the result with one entry (design 4)."""
        new = uv_lock({"six": "9" * 1_000_000, "a" * 100_000: "1"}).encode()
        found = lockfile.changes("uv", None, new)
        self.assertEqual(len(found["added"]), 2)
        for entry in found["added"]:
            self.assertLess(len(entry), 600)
            self.assertTrue(entry.endswith("..."), entry[-20:])

    def test_long_lists_are_cut(self) -> None:
        """Nor with many; the list says how many are not in it."""
        many = {f"node_modules/package-{n:06}": "1.0.0" for n in range(20_000)}
        lock, empty = npm_lock(many), npm_lock({})
        for old, new, kind in ((empty, lock, "added"), (lock, empty, "removed")):
            with self.subTest(kind=kind):
                found = lockfile.changes("npm", old, new)[kind]
                self.assertLess(len(json.dumps(found)), 200_000)
                self.assertEqual(found[0], "package-000000 1.0.0")
                left = 20_000 - (len(found) - 1)
                self.assertEqual(found[-1], f"{left} more are not listed")

    def test_many_spaces_take_little_time(self) -> None:
        """A requirements line of spaces is read at once."""
        data = b"six" + b" " * 60_000 + b"\nidna" + b" \t" * 30_000
        started = time.monotonic()
        self.assertEqual(lockfile.changes("pip", None, data)["added"], [])
        self.assertLess(time.monotonic() - started, 3)

    def test_unreadable(self) -> None:
        """The old file is the project's, the new one comes from a sandbox."""
        good = npm_lock({})
        for bad in (b"{", b"[]", b'{"packages": []}', b"\xff", b"[" * 100_000):
            with self.subTest(bad=bad[:20]):
                for old, new, code in (
                    (bad, good, contract.Exit.INVALID),
                    (good, bad, contract.Exit.REFUSED),
                ):
                    with self.assertRaises(contract.CabinError) as caught:
                        lockfile.changes("npm", old, new)
                    self.assertIs(caught.exception.code, code)
        with self.assertRaises(contract.CabinError):
            lockfile.changes("uv", None, b"= no")


if __name__ == "__main__":
    unittest.main()
