"""Tests of replacing packages and the offline build (unit D6, design 8 and 11).

The replaced sbx runs nothing inside a sandbox. So ``Sbx.run`` is replaced by one
that runs the scripts of this unit for real, against a folder that stands for the
sandbox; the project is its folder ``workspace``. A script is stopped before a
numbered change to that folder, and cabin1 at a named step.
"""

# One test module for each module of a unit, as tests/run.py lists them.
# pylint: disable=too-many-lines,too-many-public-methods,too-many-instance-attributes
from __future__ import annotations

import contextlib
import errno
import functools
import io
import itertools
import json
import os
import shutil
import subprocess  # nosec B404  # runs the sandbox side scripts
import sys
import tempfile
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from test_execute import PROJECT, SANDBOX, Host

from cabin1 import contract, operations, packages, sbx

# The changes to files that a script can be stopped before.
_CHANGES = ("rename", "replace", "mkdir", "rmdir", "unlink", "remove", "sync", "chmod")
# Put in front of a script that runs as a process of its own.
_KILLER = """
import os, shutil, signal, tempfile
def _stops(real):
    def call(*args, **options):
        with open({count!r}, "ab") as count:
            if count.tell() == {cut}:
                os.kill(os.getpid(), signal.SIGKILL)
            count.write(b".")
        return real(*args, **options)
    return call
for _name in {names!r}:
    setattr(os, _name, _stops(getattr(os, _name)))
"""


def _lock(*keys: str) -> str:
    """Return a ``package-lock.json`` with these entries."""
    return json.dumps({"lockfileVersion": 3, "packages": {key: {} for key in keys}})


_OLD_KEYS = (
    "",
    "packages/a",
    "packages/b",
    "node_modules/x",
    "packages/a/node_modules/y",
    "packages/b/node_modules/y",
)
OLD = {
    "package.json": '{"workspaces": ["packages/*"]}',
    "package-lock.json": _lock(*_OLD_KEYS),
    "uv.lock": "old uv lock",
    ".venv/pyvenv.cfg": "old venv",
    "node_modules/x/index.js": "old x",
    "packages/a/package.json": "{}",
    "packages/a/node_modules/y/index.js": "old y",
    "packages/b/package.json": "{}",
    "packages/b/node_modules/y/index.js": "old y",
    "packages/c/package.json": "{}",
    "src/main.py": "code",
    "fixtures/node_modules/z/index.js": "committed fixture",
}
STAGED = {
    "package-lock.json": _lock("", "packages/c/node_modules/y", "node_modules/x"),
    "uv.lock": "new uv lock",
    ".venv/pyvenv.cfg": "new venv",
    "node_modules/x/index.js": "new x",
    "packages/a/node_modules/y/index.js": "new y",
    "packages/c/node_modules/y/index.js": "new y",
}
FOLDERS = (
    ".venv",
    "node_modules",
    "packages/a/node_modules",
    "packages/c/node_modules",
)
FILES = ("uv.lock", "package-lock.json")
# packages/b no longer has a nested folder; the fixture is not a package folder.
_PACKAGE_PREFIXES = (
    ".venv/",
    "node_modules/",
    "packages/a/node_modules/",
    "packages/b/node_modules/",
    "packages/c/node_modules/",
)
NEW = {k: v for k, v in OLD.items() if not k.startswith(_PACKAGE_PREFIXES)} | STAGED


# The sweeps stop before every change, so they use few and small files. The set
# still has each case: a successor, none (packages/b), no predecessor
# (packages/c) and, among the lockfiles, one changed and one new.
SWEEP_OLD = {
    "package-lock.json": _lock("", "packages/b/node_modules/y"),
    "uv.lock": "old uv lock",
    ".venv/a": "old venv",
    "node_modules/x": "old x",
    "packages/b/node_modules/y": "old y",
    "packages/b/package.json": "{}",
    "packages/c/package.json": "{}",
}
SWEEP_STAGED = {
    "uv.lock": "new uv lock",
    "npm-shrinkwrap.json": _lock(""),
    ".venv/a": "new venv",
    "node_modules/x": "new x",
    "packages/c/node_modules/y": "new y",
}
SWEEP_FOLDERS = (".venv", "node_modules", "packages/c/node_modules")
SWEEP_FILES = ("uv.lock", "npm-shrinkwrap.json")
SWEEP_NEW = {
    "package-lock.json": SWEEP_OLD["package-lock.json"],
    "packages/b/package.json": "{}",
    "packages/c/package.json": "{}",
} | SWEEP_STAGED


class Stopped(BaseException):
    """The process is killed here."""


def write_tree(folder: Path, files: dict[str, str]) -> None:
    """Write these files below a folder."""
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, "utf-8")


def read_tree(folder: Path) -> dict[str, str]:
    """Return every file, link and folder below a folder."""
    found = {}
    for path in folder.rglob("*"):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink():
            found[name] = f"link to {os.readlink(path)}"
        elif path.is_dir():
            found[f"{name}/"] = ""
        else:
            found[name] = path.read_text("utf-8")
    return found


def expected(files: dict[str, str]) -> dict[str, str]:
    """Return what ``read_tree`` shows for these files."""
    found = dict(files)
    for name in files:
        parts = name.split("/")[:-1]
        for end in range(1, len(parts) + 1):
            found["/".join(parts[:end]) + "/"] = ""
    return found


class Box(Host):
    """A sandbox that is a folder of the host."""

    def setUp(self) -> None:
        super().setUp()
        top = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, top)
        self.box = top / "box"
        self.work = self.box / "workspace"
        self.count = top / "count"
        self.work.mkdir(parents=True)
        self.calls: list[list[str]] = []
        self.listed = [sbx.SandboxInfo(SANDBOX, self.sandbox_id, "running", "")]
        self.as_process = False
        self.cut: int | None = None  # stop before this change, counted from 0
        self.changes = 0
        self.stopped = False
        self.broken: dict[str, Callable[..., Any]] = {}  # calls that fail in a script
        self.at_step: str | None = None
        self.warnings: list[str] = []  # of the last recovery
        self.answer: Callable[[list[str]], sbx.Completed | None] = lambda _: None
        self.command = contract.Command(
            name="install",
            handler=lambda _: {},
            lock=contract.Lock.EXCLUSIVE,
            steps=packages.STEPS,
            recovery_steps=packages.RECOVERY_STEPS,
            options=(
                contract.Option("--project", contract.Kind.PROJECT, required=True),
            ),
            example=("--project", PROJECT),
            recover=packages.recover,
        )
        declared = contract.Context.step
        test = self

        def step(ctx: contract.Context, name: str) -> None:
            declared(ctx, name)
            if name == test.at_step:
                test.stopped = True
                raise Stopped()

        for owner, name, value in (
            (sbx.Sbx, "run", lambda _, *a, **k: self.local_run(*a, **k)),
            (sbx.Sbx, "ls", lambda _: list(self.listed)),
            (sbx.Sbx, "stop", lambda _, name: True),
            (contract.Context, "step", step),
            (contract, "discover", lambda: contract.Registry.of([self.command])),
        ):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    # --- The sandbox ----------------------------------------------------------

    def local_run(
        self,
        name: str,
        argv: Sequence[str],
        *,
        timeout_s: float,
        stdin: Any = None,
        stdout: Any = None,
    ) -> sbx.Completed:
        """Run what would run in the sandbox."""
        self.assertEqual((name, argv[0]), (SANDBOX, "timeout"))
        self.assertGreater(timeout_s, float(argv[2]))
        self.assertIsNone(stdin)
        self.assertIsNone(stdout)
        inner = list(argv[3:])
        self.calls.append(inner)
        scripted = self.answer(inner)
        if scripted is not None:
            return scripted
        self.assertEqual(inner[:3], ["python3", "-I", "-c"])
        run = self.process if self.as_process else self.here
        done = run(inner[3], inner[4:])
        if done is None:
            self.stopped = True
            raise contract.CabinError(
                contract.Exit.CUT_OFF,
                "sbx failed while the command ran.",
                next=contract.ASK_OWNER,
            )
        return done

    def process(self, script: str, args: list[str]) -> sbx.Completed | None:
        """Run a script with its own Python; None if it was killed."""
        if self.cut is not None:
            script = (
                _KILLER.format(count=str(self.count), cut=self.cut, names=_CHANGES)
                + script
            )
        done = subprocess.run(  # nosec B603  # the scripts of this unit
            [sys.executable, "-I", "-c", script, *args],
            cwd=self.work,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )
        if done.returncode < 0:
            return None
        return sbx.Completed(done.returncode, done.stdout, done.stderr)

    def _stops(self, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **options: Any) -> Any:
            if self.changes == self.cut:
                raise Stopped()
            self.changes += 1
            return real(*args, **options)

        return call

    def here(self, script: str, args: list[str]) -> sbx.Completed | None:
        """Run a script in this process, which is much faster; None if stopped."""
        code, out, err = 0, io.StringIO(), ""
        # A real sync of the whole host each time would make the sweeps slow.
        real = {n: getattr(os, n) for n in _CHANGES} | {"sync": lambda: None}
        real |= self.broken
        with contextlib.ExitStack() as undo:
            for name in _CHANGES:
                undo.enter_context(mock.patch.object(os, name, self._stops(real[name])))
            undo.enter_context(mock.patch.object(sys, "argv", ["-c", *args]))
            undo.enter_context(contextlib.chdir(self.work))
            undo.enter_context(contextlib.redirect_stdout(out))
            try:
                # The script of the unit under test, as ``python3 -c`` runs it.
                exec(  # nosec B102  # pylint: disable=exec-used
                    compile(script, "<sandbox>", "exec"), {"__name__": "__main__"}
                )
            except Stopped:
                return None
            except SystemExit as stop:
                code, err = (1, str(stop.code)) if stop.code else (0, "")
            except OSError as error:
                code, err = 1, str(error)
        return sbx.Completed(code, out.getvalue().encode(), err.encode())

    # --- A project and an install ---------------------------------------------

    def reset(self, files: dict[str, str] | None = None) -> None:
        """Make the sandbox anew, with the old packages."""
        shutil.rmtree(self.box, ignore_errors=True)
        self.work.mkdir(parents=True)
        write_tree(self.work, OLD if files is None else files)

    def context(self) -> contract.Context:
        """Return the context of ``install``."""
        return contract.Context(self.command, {"project": PROJECT})

    def arm(self, cut: int | None, step: str | None) -> None:
        """Say where the next run is stopped."""
        self.cut, self.at_step = cut, step
        self.changes, self.stopped = 0, False
        self.count.unlink(missing_ok=True)

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def install(
        self,
        folders: Sequence[str] = FOLDERS,
        files: Sequence[str] = FILES,
        staged: dict[str, str] | None = None,
        cut: int | None = None,
        step: str | None = None,
        prepare: Callable[[str], None] | None = None,
    ) -> contract.Context:
        """Do what ``install`` does once the packages arrived.

        ``stopped`` says afterwards whether it was stopped.
        """
        ctx = self.context()
        self.arm(cut, step)
        with contextlib.suppress(Stopped):
            try:
                with operations.operation(
                    ctx, PROJECT, SANDBOX, self.sandbox_id
                ) as operation:
                    stage = f"../.cabin1-install-{operation.id}"
                    (self.work / stage).mkdir()
                    write_tree(self.work / stage, STAGED if staged is None else staged)
                    if prepare:
                        prepare(stage)
                    packages.replace(ctx, operation, PROJECT, stage, folders, files)
            except contract.CabinError:
                if not self.stopped:
                    raise
        return ctx

    def recover(self, cut: int | None = None, step: str | None = None) -> list[str]:
        """Settle what was interrupted, as the next command does."""
        ctx = self.context()
        self.arm(cut, step)
        done: list[str] = []
        with contextlib.suppress(Stopped):
            try:
                done = operations.settle(ctx, PROJECT, 1)
            except contract.CabinError:
                if not self.stopped:
                    raise
        self.warnings = ctx.warnings
        return done

    def records(self) -> list[contract.OperationRecord]:
        """Return the unfinished operation records."""
        return operations.unfinished(PROJECT, [])

    def recorded_final(self) -> bool:
        """Tell whether the host has recorded the new packages as final."""
        self.assertEqual(len(self.records()), 1)
        record = self.records()[0]
        return bool(record["data"].get("replace", {}).get("final"))

    def assert_set(self, files: dict[str, str]) -> None:
        """The project holds exactly this, and nothing is left beside it."""
        self.assertEqual(read_tree(self.work), expected(files))
        self.assertEqual([p.name for p in self.box.iterdir()], ["workspace"])


def _says(output: bytes, _argv: list[str]) -> sbx.Completed:
    return sbx.Completed(0, output)


class ReplaceTest(Box):
    """A replacement that runs to its end."""

    def test_the_whole_set_is_replaced(self) -> None:
        """Old folders go, the lockfiles change, other folders stay (T-81)."""
        self.reset()
        ctx = self.install()
        self.assert_set(NEW)
        self.assertEqual(self.records(), [])
        self.assertIs(ctx.changed, contract.Changed.YES)
        self.assertEqual(ctx.warnings, [])

    def test_real_processes(self) -> None:
        """The scripts run by themselves, isolated."""
        self.reset()
        self.as_process = True
        self.install()
        self.assert_set(NEW)

    def test_an_installed_tree_names_a_member(self) -> None:
        """A nested folder that only npm's own list knows is removed as well."""
        old = OLD | {
            "package.json": "{}",
            "package-lock.json": _lock(""),
            "node_modules/.package-lock.json": _lock("packages/b/node_modules/y"),
        }
        self.reset(old)
        self.install(
            folders=("node_modules",), files=(), staged={"node_modules/n": "n"}
        )
        # ``.venv`` of this uv project has no successor, so it goes too.
        gone = (".venv/", "node_modules/", "packages/b/node_modules/")
        kept = {k: v for k, v in old.items() if not k.startswith(gone)}
        kept["node_modules/n"] = "n"
        # packages/a is not named anywhere, so its folder is not a package folder.
        self.assert_set(kept)

    def test_python_only_leaves_node_modules(self) -> None:
        """Without an npm lockfile no ``node_modules`` folder is part of the set."""
        old = {"uv.lock": "u", ".venv/a": "old", "node_modules/kept": "k"}
        self.reset(old)
        self.install(folders=(".venv",), files=(), staged={".venv/b": "new"})
        self.assert_set({"uv.lock": "u", ".venv/b": "new", "node_modules/kept": "k"})

    def test_npm_without_packages(self) -> None:
        """The old folder goes even if the install has none, and ``.venv`` stays."""
        old = {"package-lock.json": _lock(""), "node_modules/x": "x", ".venv/a": "a"}
        self.reset(old)
        self.install(folders=(), files=(), staged={})
        self.assert_set({"package-lock.json": _lock(""), ".venv/a": "a"})

    def test_a_first_install(self) -> None:
        """Nothing old, a new folder and a new lockfile."""
        self.reset({"package.json": "{}", "uv.lock": "u"})
        self.install(
            folders=("node_modules",),
            files=("package-lock.json",),
            staged={"node_modules/x": "x", "package-lock.json": _lock("")},
        )
        self.assert_set(
            {
                "package.json": "{}",
                "uv.lock": "u",
                "node_modules/x": "x",
                "package-lock.json": _lock(""),
            }
        )

    def test_links_move_as_they_are(self) -> None:
        """A linked old folder is moved as a link; its target is not touched."""
        self.reset({"uv.lock": "u", "elsewhere/kept": "k"})
        (self.work / ".venv").symlink_to("elsewhere")
        self.install(folders=(".venv",), files=(), staged={".venv/b": "new"})
        self.assert_set({"uv.lock": "u", "elsewhere/kept": "k", ".venv/b": "new"})

    def test_an_unreadable_lockfile_is_reported(self) -> None:
        """What cannot say where packages are is named in a warning."""
        self.reset(OLD | {"package-lock.json": "<<<<<<< conflict"})
        ctx = self.install()
        self.assert_set(NEW)
        self.assertEqual(len(ctx.warnings), 1)
        self.assertIn("package-lock.json", ctx.warnings[0])

    def test_names_outside_the_set_are_refused(self) -> None:
        """Nothing runs for a folder or file that cannot be part of the set."""
        for folders, files in (
            (["../x"], []),
            (["/etc"], []),
            (["src"], []),
            (["packages/a/.venv"], []),
            (["node_modules/x/node_modules"], []),
            (["./node_modules"], []),
            ([], ["node_modules/x"]),
            ([], ["../uv.lock"]),
        ):
            with self.subTest(folders=folders, files=files):
                self.reset()
                self.calls.clear()
                with self.assertRaises(contract.CabinError) as caught:
                    self.install(folders=folders, files=files)
                self.assertIs(caught.exception.code, contract.Exit.REFUSED)
                self.assertEqual(self.calls, [])
                self.assertEqual(read_tree(self.work), expected(OLD))
                self.recover()

    def test_the_stage_is_beside_the_project(self) -> None:
        """Another folder is a mistake of the caller."""
        self.reset()
        ctx = self.context()
        with operations.operation(ctx, PROJECT, SANDBOX, self.sandbox_id) as operation:
            for stage in ("stage", "../other", "../.cabin1-install-a/../x"):
                with self.subTest(stage=stage), self.assertRaises(ValueError):
                    packages.replace(ctx, operation, PROJECT, stage, [], [])
        self.assertEqual(self.calls, [])

    def _refused_in_the_sandbox(self, prepare: Callable[[str], None]) -> None:
        with self.assertRaises(contract.CabinError) as caught:
            self.install(prepare=prepare)
        self.assertIs(caught.exception.code, contract.Exit.COMMAND_FAILED)
        self.recover()
        self.assertEqual([p.name for p in self.box.iterdir()], ["workspace"])

    def test_a_missing_staged_folder(self) -> None:
        """Nothing is moved unless everything that was staged is there."""
        self.reset()
        self._refused_in_the_sandbox(
            lambda stage: shutil.rmtree(self.work / stage / "node_modules")
        )
        self.assertEqual(read_tree(self.work), expected(OLD))

    def test_a_member_behind_a_link(self) -> None:
        """A new folder is never put through a symbolic link."""
        self.reset({k: v for k, v in OLD.items() if not k.startswith("packages/c/")})
        (self.work / "packages" / "c").symlink_to("../src")
        before = read_tree(self.work)
        self._refused_in_the_sandbox(lambda _: None)
        self.assertEqual(read_tree(self.work), before)

    def test_a_hostile_listing(self) -> None:
        """What the sandbox says is checked before anything is moved."""
        for answer in (
            b'{"old": ["../x"], "unread": []}',
            b'{"old": ["src"], "unread": []}',
            b'{"old": "node_modules", "unread": []}',
            b'{"old": [1], "unread": []}',
            b'{"old": [], "unread": 1}',
            b"[]",
            b"not JSON",
        ):
            with self.subTest(answer=answer):
                self.reset()
                self.calls.clear()
                self.answer = functools.partial(_says, answer)
                with self.assertRaises(contract.CabinError) as caught:
                    self.install()
                self.assertIs(caught.exception.code, contract.Exit.REFUSED)
                self.assertEqual(len(self.calls), 1)
                self.answer = lambda _: None
                self.recover()
                self.assert_set(OLD)

    def test_old_files_that_cannot_be_deleted(self) -> None:
        """The new set stays and the leftover is reported."""
        self.reset()

        def refuse(*_args: Any, **_options: Any) -> None:
            raise PermissionError("not permitted")

        self.broken = {"unlink": refuse}
        ctx = self.install()
        self.assertEqual(read_tree(self.work), expected(NEW))
        self.assertEqual(len(ctx.warnings), 1)
        self.assertIn(".cabin1-install-", ctx.warnings[0])
        self.assertEqual(self.records(), [])


class InterruptionTest(Box):
    """Every stop ends with one complete set (T-75)."""

    def interrupt(self, cut: int | None = None, step: str | None = None) -> None:
        """Start anew and replace the small set, stopped where said."""
        self.reset(SWEEP_OLD)
        self.install(SWEEP_FOLDERS, SWEEP_FILES, SWEEP_STAGED, cut=cut, step=step)

    def _expected(self) -> dict[str, str]:
        return SWEEP_NEW if self.recorded_final() else SWEEP_OLD

    def _settle_all(self, want: dict[str, str]) -> None:
        self.recover()
        self.assert_set(want)
        self.assertEqual(self.records(), [])

    def test_every_change_and_every_change_of_the_recovery(self) -> None:
        """Stop before each change of a script, then of the recovery too."""
        seen = set()
        for cut in itertools.count():
            self.interrupt(cut=cut)
            if not self.stopped:
                self.assert_set(SWEEP_NEW)
                break
            want = self._expected()
            seen.add(self.recorded_final())
            for again in itertools.count():
                if again:
                    self.interrupt(cut=cut)
                self.recover(cut=again)
                stopped = self.stopped
                with self.subTest(cut=cut, recovery=again):
                    self._settle_all(want)
                if not stopped:
                    break
        self.assertEqual(seen, {False, True})

    def test_every_step_and_every_change_of_the_recovery(self) -> None:
        """Stop cabin1 at each step; before "final" is recorded it is undone."""
        for step, want in (
            ("set-recorded", SWEEP_OLD),
            ("set-swapped", SWEEP_OLD),
            ("set-final", SWEEP_NEW),
        ):
            for again in itertools.count():
                self.interrupt(step=step)
                self.assertTrue(self.stopped)
                self.recover(cut=again)
                stopped = self.stopped
                with self.subTest(step=step, recovery=again):
                    self._settle_all(want)
                if not stopped:
                    break

    def test_every_step_of_the_recovery(self) -> None:
        """Stop the recovery between its scripts."""
        for step, want, at in (
            ("set-swapped", SWEEP_OLD, "set-restore"),
            ("set-swapped", SWEEP_OLD, "set-discard"),
            ("set-final", SWEEP_NEW, "set-discard"),
        ):
            with self.subTest(step=step, recovery=at):
                self.interrupt(step=step)
                self.recover(step=at)
                self.assertTrue(self.stopped)
                self._settle_all(want)

    def test_killed_processes(self) -> None:
        """The same with scripts that are really killed."""
        self.as_process = True
        for cut in itertools.count():
            self.interrupt(cut=cut)
            if not self.stopped:
                break
            want = self._expected()
            # The recovery is killed at the same number of changes, if it has them.
            self.recover(cut=cut)
            with self.subTest(cut=cut):
                self._settle_all(want)

    def test_what_the_recovery_says(self) -> None:
        """It tells whether the old or the new packages are in place."""
        for step, word in (("set-swapped", "previous"), ("set-final", "new")):
            self.reset()
            self.install(step=step)
            (message,) = self.recover()
            self.assertIn(word, message)


class RecoveryTest(Box):
    """What the recovery does with what it finds."""

    def test_a_full_disk_does_not_block_it(self) -> None:
        """Undoing and discarding need no new file or folder."""

        def full(*_args: Any, **_options: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        for step, want in (("set-swapped", OLD), ("set-final", NEW)):
            with self.subTest(step=step):
                self.reset()
                self.install(step=step)
                self.broken = {"mkdir": full}
                self.recover()
                self.assert_set(want)
                self.broken = {}

    def test_a_recovery_that_fails(self) -> None:
        """The record stays, and no command is suggested that would fail again."""
        self.reset()
        self.install(step="set-swapped")
        self.answer = lambda argv: (
            sbx.Completed(1, b"", b"Permission denied")
            if argv[0] == "python3"
            else sbx.Completed(0)
        )
        with self.assertRaises(contract.CabinError) as caught:
            self.recover()
        self.assertIs(caught.exception.code, contract.Exit.COMMAND_FAILED)
        self.assertEqual(caught.exception.next, contract.ASK_OWNER)
        self.assertEqual(len(self.records()), 1)
        self.answer = lambda _: None
        self.recover()
        self.assert_set(OLD)

    def _interrupt(self, data: dict[str, Any] | None = None) -> str:
        """Leave a record and a stage as an ``install`` before ``replace`` does."""
        self.reset()
        ctx = self.context()
        with contextlib.suppress(Stopped):
            with operations.operation(
                ctx, PROJECT, SANDBOX, self.sandbox_id
            ) as operation:
                stage = f"../.cabin1-install-{operation.id}"
                write_tree(self.work / stage, STAGED)
                if data:
                    operation.note(**data)
                raise Stopped()
        return operation.id

    def test_interrupted_before_the_replacement(self) -> None:
        """Only the stage is removed."""
        self._interrupt()
        (message,) = self.recover()
        self.assertIn("unfinished", message)
        self.assert_set(OLD)

    def test_interrupted_before_the_stage(self) -> None:
        """Nothing to do is not reported."""
        ident = self._interrupt()
        shutil.rmtree(self.box / f".cabin1-install-{ident}")
        self.assertEqual(self.recover(), [])
        self.assertEqual(self.records(), [])

    def test_another_sandbox_is_not_touched(self) -> None:
        """A sandbox with another ID, or none, gets no command."""
        for listed in (
            [],
            [sbx.SandboxInfo(SANDBOX, "another", "running", "")],
        ):
            with self.subTest(listed=listed):
                self.listed = [sbx.SandboxInfo(SANDBOX, self.sandbox_id, "stopped", "")]
                self._interrupt()
                self.listed = listed
                self.calls.clear()
                (message,) = self.recover()
                self.assertIn("not touched", message)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.records(), [])

    def test_a_record_with_unsafe_content(self) -> None:
        """Paths of a record are checked like any other."""
        good = {
            "stage": "../.cabin1-install-a",
            "old": [],
            "new": [],
            "final": False,
        }
        for change in (
            {"stage": "../.."},
            {"old": ["src"]},
            {"old": ["../node_modules"]},
            {"new": ["/etc/passwd"]},
            {"new": "uv.lock"},
            {"final": "yes"},
        ):
            with self.subTest(change=change):
                self._interrupt({"replace": good | change})
                self.calls.clear()
                with self.assertRaises(contract.CabinError) as caught:
                    self.recover()
                self.assertEqual(caught.exception.next, contract.ASK_OWNER)
                self.assertEqual(self.calls, [])
                shutil.rmtree(self.env.state / "projects" / PROJECT / "operations")


_UV_SYNC = ["uv", "sync", "--locked", "--offline", "--no-build-isolation"]
_UV_LOCK = """
version = 1
[[package]]
name = "demo"
version = "0.1.0"
source = { editable = "." }
[[package]]
name = "helper"
version = "0.1.0"
source = { directory = "libs/helper" }
[[package]]
name = "six"
version = "1.17.0"
source = { registry = "https://pypi.org/simple" }
"""
_PYPROJECT = """
[build-system]
requires = ["hatchling>=1.0", "six"]
build-backend = "hatchling.build"
"""
_UV_BUILD = """
[build-system]
requires = ["uv_build>=0.8"]
build-backend = "uv_build"
"""


class BuildTest(Box):
    """The offline build of the project's own packages."""

    def build(self, manager: str = "uv") -> tuple[dict[str, Any], contract.Context]:
        """Build and return the result."""
        ctx = self.context()
        return packages.build_local(ctx, PROJECT, manager), ctx

    def fails(self, stderr: bytes) -> None:
        """Let ``uv sync`` fail with this message."""
        self.answer = lambda argv: (
            sbx.Completed(1, b"", stderr) if argv == _UV_SYNC else None
        )

    def test_built(self) -> None:
        """``uv sync`` offline and without build isolation."""
        self.answer = lambda _: sbx.Completed(0, b"", b"Installed 1 package\n")
        result, ctx = self.build()
        self.assertEqual(self.calls, [_UV_SYNC])
        self.assertEqual(result["status"], "installed")
        self.assertEqual(ctx.warnings, [])

    def test_the_missing_build_tool_is_named(self) -> None:
        """What a local package needs and the lockfile lacks (T-78)."""
        self.reset(
            {
                "uv.lock": _UV_LOCK,
                "pyproject.toml": _PYPROJECT,
                "libs/helper/pyproject.toml": _UV_BUILD,
            }
        )
        self.fails(b"error: Failed to build demo\n")
        result, ctx = self.build()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["missing_build_tools"], ["hatchling"])
        self.assertIn("Failed to build", result["stderr"])
        (warning,) = ctx.warnings
        self.assertIn("hatchling", warning)
        self.assertIn("--update-lockfile", warning)

    def test_a_tool_that_is_locked_but_not_installed(self) -> None:
        """The error of Python names it."""
        self.reset({"uv.lock": _UV_LOCK, "pyproject.toml": "", "libs/helper/x": ""})
        self.fails(b"ModuleNotFoundError: No module named 'flit_core.buildapi'\n")
        result, _ = self.build()
        self.assertEqual(result["missing_build_tools"], ["flit-core"])

    def test_another_failure(self) -> None:
        """No build tool is named when none is missing."""
        self.reset({"uv.lock": "version = 1\n"})
        self.fails(b"error: something else\n")
        result, ctx = self.build()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["missing_build_tools"], [])
        self.assertEqual(len(ctx.warnings), 1)

    def test_sbx_fails(self) -> None:
        """A cut off build is reported, not raised."""

        def answer(_argv: list[str]) -> sbx.Completed:
            raise contract.CabinError(
                contract.Exit.CUT_OFF, "sbx failed.", next=contract.ASK_OWNER
            )

        self.answer = answer
        result, ctx = self.build()
        self.assertEqual(result["status"], "failed")
        self.assertIn("sbx failed", ctx.warnings[0])

    def test_nothing_to_build(self) -> None:
        """npm links its workspaces itself; pip projects have requirements only."""
        for manager in ("npm", "pip"):
            result, ctx = self.build(manager)
            self.assertEqual(result["status"], "not_needed")
            self.assertEqual(ctx.warnings, [])
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
