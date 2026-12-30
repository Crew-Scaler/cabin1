"""Tests of ``cabin1 cp`` and file streaming (unit C7, design 10 "Copying").

The replaced sbx runs nothing inside a sandbox. So the functions that move files
are tested here with ``Sbx.run`` replaced by one that runs the command of the
sandbox on the host, in a folder that stands for the project.
"""

from __future__ import annotations

import contextlib
import functools
import io
import os
import shutil
import subprocess  # nosec B404  # runs the sandbox side scripts
import sys
import tarfile
import tempfile
import time
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from unittest import mock

from test_execute import PROJECT, SANDBOX, Host, configure

from cabin1 import contract, copy, execute, paths, sbx


class Local(Host):
    """The sandbox is a folder of the host."""

    def setUp(self) -> None:
        super().setUp()
        self.work = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.work)
        self.box = self.work / "box"
        self.host = self.work / "host"
        self.box.mkdir()
        self.host.mkdir()
        self.calls: list[list[str]] = []
        self.answer: Callable[[BinaryIO | None], sbx.Completed] | None = None
        running = sbx.SandboxInfo(SANDBOX, self.sandbox_id, "running", "")
        # A bound method gets no client; a function set on the class does.
        for name, value in (("run", self.local_run), ("ls", lambda _: [running])):
            patch = mock.patch.object(sbx.Sbx, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def local_run(
        self,
        name: str,
        argv: Sequence[str],
        *,
        timeout_s: float,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> sbx.Completed:
        """Run what would run in the sandbox."""
        self.assertEqual((name, argv[0]), (SANDBOX, "timeout"))
        self.assertGreater(timeout_s, float(argv[2]))
        self.calls.append(list(argv))
        if self.answer:
            return self.answer(stdout)
        inner = list(argv[3:])
        if inner[0] == "python3":
            inner[0] = sys.executable
        done = subprocess.run(  # nosec B603  # the scripts of this unit
            inner,
            cwd=self.box,
            stdin=subprocess.DEVNULL if stdin is None else stdin,
            stdout=subprocess.PIPE if stdout is None else stdout,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
        return sbx.Completed(done.returncode, done.stdout or b"", done.stderr)

    def context(self) -> contract.Context:
        """Return the context of ``cp``."""
        return contract.Context(copy.COMMANDS[0], {"project": PROJECT})

    def names(self, folder: Path) -> list[str]:
        """Return everything below a folder."""
        return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))

    def put(self, folder: Path, name: str, text: str = "x") -> None:
        """Write a file."""
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, "utf-8")

    def refused(
        self, call: Callable[[], object], code: contract.Exit = contract.Exit.INVALID
    ) -> contract.CabinError:
        """Return the error of a copy that must not happen."""
        with self.assertRaises(contract.CabinError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class SendTest(Local):
    """Files into the sandbox."""

    def send(self, *names: str, to: str = "in") -> None:
        """Send files of the host folder."""
        copy.send_files(self.context(), SANDBOX, self.host, names, PurePosixPath(to))

    def test_files_and_links(self) -> None:
        """Names, content, modes and links arrive; nothing temporary stays."""
        self.put(self.host, "a.txt", "one")
        self.put(self.host, "sub/b.sh", "two")
        (self.host / "sub" / "b.sh").chmod(0o755)
        (self.host / "link").symlink_to("a.txt")
        self.put(self.box, "in/kept", "old")
        self.put(self.box, "in/a.txt", "older")
        self.send("a.txt", "sub/b.sh", "link")
        self.assertEqual(
            self.names(self.box / "in"),
            ["a.txt", "kept", "link", "sub", "sub/b.sh"],
        )
        self.assertEqual((self.box / "in" / "a.txt").read_text("utf-8"), "one")
        self.assertEqual(os.readlink(self.box / "in" / "link"), "a.txt")
        self.assertTrue(os.access(self.box / "in" / "sub" / "b.sh", os.X_OK))

    def test_unsafe_names_and_links(self) -> None:
        """Nothing is sent when one name or link is unsafe."""
        self.put(self.work, "secret")
        self.put(self.host, "a")
        (self.host / "out").symlink_to("../secret")
        os.link(self.work / "secret", self.host / "hard")
        for name in ("../secret", "out", "hard", "/etc/hosts"):
            with self.subTest(name=name):
                self.refused(functools.partial(self.send, "a", name))
        self.assertEqual(self.calls, [])

    def test_a_relative_folder_is_checked_where_it_is(self) -> None:
        """The link checks look at the files that are sent, not beside them."""
        self.put(self.host, "a")
        self.put(self.host, "sub/b")
        real = paths.check_local
        checked: list[bool] = []

        def watch(path: Path, root: Path | None = None) -> Path:
            checked.append((path if root is None else root / path).exists())
            return real(path, root)

        with contextlib.chdir(self.work):
            with mock.patch.object(paths, "check_local", watch):
                copy.send_files(
                    self.context(),
                    SANDBOX,
                    Path("host"),
                    ["a", "sub/b"],
                    PurePosixPath("in"),
                )
        self.assertEqual(checked, [True, True])

    def test_an_incomplete_stream(self) -> None:
        """No file gets its name unless all of them arrived."""
        self.put(self.host, "a")
        self.put(self.host, "b")
        real = tarfile.TarFile.addfile

        def only_first(tar: tarfile.TarFile, info: Any, *rest: Any) -> None:
            if info.name == "a":
                real(tar, info, *rest)

        with mock.patch.object(tarfile.TarFile, "addfile", only_first):
            self.refused(lambda: self.send("a", "b"), contract.Exit.COMMAND_FAILED)
        self.assertEqual(self.names(self.box / "in"), [])

    def test_interrupted_before_the_rename(self) -> None:
        """Only a temporary name is left."""
        self.put(self.host, "a")
        answered = iter((0, 1))

        def answer(_stdout: BinaryIO | None) -> sbx.Completed:
            if next(answered):
                raise KeyboardInterrupt
            return sbx.Completed(0)

        self.answer = answer
        with self.assertRaises(KeyboardInterrupt):
            self.send("a")
        self.assertEqual(len(self.calls), 2)
        self.assertFalse((self.box / "in" / "a").exists())


class ReceiveTest(Local):
    """Files out of the sandbox, with the checks of publishing."""

    def receive(self, source: str, to: Path) -> list[str]:
        """Copy out of the sandbox."""
        return copy.receive_files(self.context(), SANDBOX, PurePosixPath(source), to)

    def archive(self, *members: tuple[str, bytes, str]) -> None:
        """Let the sandbox answer with these members: name, type, link target."""
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as tar:
            for name, kind, target in members:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = target
                tar.addfile(info)

        self.send_back(data.getvalue())

    def send_back(self, content: bytes) -> None:
        """Let the sandbox write these bytes."""

        def answer(stdout: BinaryIO | None) -> sbx.Completed:
            if stdout is None:
                self.fail("the output is not redirected")
            stdout.write(content)
            return sbx.Completed(0)

        self.answer = answer

    def test_a_file(self) -> None:
        """To a new name, over an old file, or into a folder."""
        self.put(self.box, "d/a.txt", "one")
        to = self.host / "b.txt"
        self.assertEqual(self.receive("d/a.txt", to), ["b.txt"])
        self.put(self.box, "d/a.txt", "two")
        self.receive("d/a.txt", to)
        self.assertEqual(to.read_text("utf-8"), "two")
        self.assertEqual(self.receive("d/a.txt", self.host), ["a.txt"])
        self.assertEqual(self.names(self.host), ["a.txt", "b.txt"])

    def test_a_folder(self) -> None:
        """Into a new folder, with links that stay inside."""
        self.put(self.box, "d/a", "one")
        self.put(self.box, "d/sub/run", "two")
        (self.box / "d" / "sub" / "run").chmod(0o4777)
        (self.box / "d" / "empty").mkdir()
        (self.box / "d" / "link").symlink_to("sub/run")
        to = self.host / "out"
        self.assertEqual(self.receive("d", to), ["a", "link", "sub/run"])
        self.assertEqual(self.names(to), ["a", "empty", "link", "sub", "sub/run"])
        self.assertEqual(os.readlink(to / "link"), "sub/run")
        self.assertEqual((to / "sub" / "run").stat().st_mode & 0o7777, 0o755)
        self.assertEqual(self.names(self.host)[0], "out")
        self.assertEqual(len(list(self.host.iterdir())), 1)

    def test_a_folder_with_files_is_not_merged_into(self) -> None:
        """What is on the host is never mixed with what the sandbox sends."""
        self.put(self.box, "d/a")
        self.put(self.host, "out/mine", "keep")
        self.refused(
            lambda: self.receive("d", self.host / "out"), contract.Exit.CONFLICT
        )
        self.assertEqual(self.names(self.host), ["out", "out/mine"])

    def test_unsafe_exports(self) -> None:
        """Every entry that publishing rejects (T-19)."""
        root = (".", tarfile.DIRTYPE, "")
        cases = {
            "git": ("./.GIT/config", tarfile.REGTYPE, ""),
            "dot-dot": ("./../x", tarfile.REGTYPE, ""),
            "absolute": ("/etc/x", tarfile.REGTYPE, ""),
            "escaping link": ("./l", tarfile.SYMTYPE, "../x"),
            "hardlink": ("./h", tarfile.LNKTYPE, "./a"),
            "device": ("./c", tarfile.CHRTYPE, ""),
            "fifo": ("./p", tarfile.FIFOTYPE, ""),
        }
        for label, member in cases.items():
            with self.subTest(label):
                self.archive(root, member)
                error = self.refused(lambda: self.receive(".", self.host / "out"))
                self.assertTrue(error.data["problems"])
                self.assertEqual(self.names(self.host), [])
        self.archive(root, ("./A", tarfile.REGTYPE, ""), ("./a", tarfile.REGTYPE, ""))
        self.refused(lambda: self.receive(".", self.host / "out"))
        self.assertEqual(self.names(self.host), [])

    def test_the_source_itself(self) -> None:
        """A link, a missing path and a path inside ``.git``."""
        self.put(self.box, "a")
        (self.box / "l").symlink_to("a")
        self.refused(lambda: self.receive("l", self.host / "out"))
        self.refused(
            lambda: self.receive("none", self.host / "out"), contract.Exit.NOT_FOUND
        )
        before = len(self.calls)
        self.refused(lambda: self.receive(".git/config", self.host / "out"))
        self.refused(lambda: self.receive("../a", self.host / "out"))
        self.assertEqual(len(self.calls), before)
        self.assertEqual(self.names(self.host), [])

    def test_not_an_archive(self) -> None:
        """Whatever else the sandbox sends is refused."""
        self.send_back(b"junk" * 1000)
        self.refused(
            lambda: self.receive(".", self.host / "out"),
            contract.Exit.COMMAND_FAILED,
        )
        self.assertEqual(self.names(self.host), [])

    def test_the_state_folder_is_not_a_target(self) -> None:
        """A sandbox never writes what cabin1 trusts."""
        self.put(self.box, "a")
        for to in (self.env.state / "repos.json", self.env.state):
            with self.subTest(to=to.name):
                self.refused(functools.partial(self.receive, "a", to))
        self.assertEqual(self.calls, [])

    def test_time_limit(self) -> None:
        """Exit code 7, nothing is written and a stop is pending."""
        self.answer = lambda _: sbx.Completed(124, timed_out=True)
        self.refused(
            lambda: self.receive("a", self.host / "out"), contract.Exit.TIMEOUT
        )
        self.assertIsNotNone(execute.pending_stop(PROJECT))
        self.assertEqual(self.names(self.host), [])


class CopyOutLimitTest(Local):
    """``copy_out_max_bytes`` holds for the transfer and for what is in it."""

    LIMIT = 100_000

    def setUp(self) -> None:
        super().setUp()
        configure(self.env, copy_out_max_bytes=self.LIMIT)
        self.ctx = self.context()

    def receive(self, source: str) -> list[str]:
        """Copy out of the sandbox into a new name."""
        path = PurePosixPath(source)
        return copy.receive_files(self.ctx, SANDBOX, path, self.host / "out")

    def too_large(self, source: str) -> None:
        """8, nothing written and nothing reported as changed."""
        error = self.refused(lambda: self.receive(source), contract.Exit.REFUSED)
        self.assertIn("copy_out_max_bytes", error.message)
        self.assertIn(str(self.LIMIT), error.message)
        self.assertEqual(error.next, "cabin1 exec --project t-1 -- ls -la")
        self.assertIs(self.ctx.changed, contract.Changed.NO)
        self.assertEqual(self.names(self.host), [])

    def sparse(self, *sizes: int) -> None:
        """Let the sandbox send files that declare these sizes with one byte."""
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as tar:
            top = tarfile.TarInfo(".")
            top.type = tarfile.DIRTYPE
            tar.addfile(top)
            for number, size in enumerate(sizes):
                info = tarfile.TarInfo(f"./f{number}")
                info.size = 1
                info.pax_headers = {
                    "GNU.sparse.map": "0,1",
                    "GNU.sparse.size": str(size),
                }
                tar.addfile(info, io.BytesIO(b"x"))
        content = data.getvalue()
        self.assertLess(len(content), self.LIMIT)

        def answer(stdout: BinaryIO | None) -> sbx.Completed:
            if stdout is None:
                self.fail("the output is not redirected")
            stdout.write(content)
            return sbx.Completed(0)

        self.answer = answer

    def test_the_transfer(self) -> None:
        """What passes the limit is not kept, and no stop is left pending."""

        def answer(stdout: BinaryIO | None) -> sbx.Completed:
            if stdout is None:
                self.fail("the output is not redirected")
            for _ in range(100):
                stdout.write(b"x" * 10_000)
            self.fail("the transfer went on")

        self.answer = answer
        self.too_large("a")
        # Only the script that packs was cut off, which changes nothing.
        self.assertIsNone(execute.pending_stop(PROJECT))

    def test_sparse_files(self) -> None:
        """The declared size of a sparse file is what counts."""
        self.sparse(10_000_000)
        self.too_large("d")

    def test_sparse_files_together(self) -> None:
        """The total counts, not one file."""
        self.sparse(60_000, 60_000)
        self.too_large("d")

    def test_a_negative_size(self) -> None:
        """A negative size cannot make room for a large file."""
        self.sparse(10_000_000, -9_950_000)
        error = self.refused(lambda: self.receive("d"), contract.Exit.COMMAND_FAILED)
        self.assertIn("negative size", error.message)
        self.assertEqual(self.names(self.host), [])

    def test_sparse_files_within_the_limit(self) -> None:
        """Up to the limit they are written in full."""
        self.sparse(60_000, 40_000)
        self.assertEqual(self.receive("d"), ["f0", "f1"])
        self.assertEqual((self.host / "out" / "f0").stat().st_size, 60_000)


def sent_back(text: str, folder: bool = False) -> str:
    """Return what a sandbox sends, as the replaced sbx prints it.

    It is one file, or a folder that has the file ``a``.
    """
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        if folder:
            top = tarfile.TarInfo(".")
            top.type = tarfile.DIRTYPE
            tar.addfile(top)
        info = tarfile.TarInfo("./a" if folder else ".")
        info.size = len(text)
        tar.addfile(info, io.BytesIO(text.encode("ascii")))
    return data.getvalue().decode("ascii")


class CommandHost(Host):
    """``cabin1 cp`` as a process, with host files in and beside staging."""

    @property
    def staging(self) -> Path:
        """The host staging folder of the project."""
        return contract.paths().staging(PROJECT)

    def source(self, name: str = "in.txt") -> Path:
        """Return a file to copy, in the staging folder."""
        path = self.staging / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text("content-to-copy\n", "utf-8")
        return path

    def secret(self) -> Path:
        """Return a file of the owner outside the staging folder."""
        path = self.env.tmp / "secret"
        path.write_text("secret-of-the-owner\n", "utf-8")
        return path

    def cp(self, *argv: str, code: int = 0) -> dict[str, Any]:
        """Run ``cabin1 cp``."""
        return self.run_cabin1("cp", "--project", PROJECT, *argv, code=code)


class CommandTest(CommandHost):
    """What ``cabin1 cp`` does."""

    def test_copy_in(self) -> None:
        """A tar stream on stdin, then the rename; no marker stays."""
        data = self.cp("--in", str(self.source()), "--to", "d/new.txt")
        self.assertEqual(data["files"], ["d/new.txt"])
        self.assertIs(data["cleanup_pending"], False)
        calls = [c for c in self.env.fake.calls() if "timeout" in c["argv"]]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["argv"][:4], ["exec", "--no-input", "-i", SANDBOX])
        self.assertIn("content-to-copy", calls[0]["stdin"])
        self.assertIn("new.txt", calls[0]["stdin"])
        self.assertNotIn("-i", calls[1]["argv"][:3])
        self.assertEqual(self.markers(), [])
        self.assertEqual(self.env.steps_reached(), ["marker", "copy", "rename"])

    def test_relative_host_paths(self) -> None:
        """A relative host path is below the staging folder."""
        self.source()
        self.source("tree/sub/a")
        data = self.cp("--in", "in.txt", "--to", "x")
        self.assertEqual(data["files"], ["x"])
        data = self.cp("--in", "tree", "--to", "d")
        self.assertEqual(data["files"], ["d/sub/a"])
        data = self.cp("--in", "tree/sub/a", "--to", "e/")
        self.assertEqual(data["files"], ["e/a"])

    def test_unsafe_paths_and_links(self) -> None:
        """Before sbx is asked: 2 for the sandbox side, 8 for the host side."""
        source = str(self.source())
        link = self.staging / "link"
        link.symlink_to("in.txt")
        (self.staging / "folder").mkdir()
        (self.staging / "folder" / "l").symlink_to("../in.txt")
        for code, argv in (
            (2, ("--in", source, "--to", "../x")),
            (2, ("--in", source, "--to", "/etc/x")),
            (8, ("--in", str(link), "--to", "x")),
            (8, ("--in", "folder", "--to", "x")),
            (2, ("--out", "../x", "--to", "o")),
            (2, ("--out", ".git/config", "--to", "o")),
            (8, ("--out", "x", "--to", str(link))),
        ):
            with self.subTest(argv=argv):
                data = self.cp(*argv, code=code)
                self.assertEqual(data["changed"], "no")
        self.assertEqual(self.env.fake.calls(), [])

    def test_one_direction(self) -> None:
        """Neither both nor none."""
        self.cp("--to", "x", code=2)
        self.cp("--in", "a", "--out", "b", "--to", "x", code=2)

    def test_missing_source(self) -> None:
        """Exit code 4, with the name of the staging folder."""
        for argv in (
            ("--in", "none", "--to", "x"),
            ("--in", "none/deeper", "--to", "x"),
            ("--out", "a", "--to", "none/b"),
        ):
            with self.subTest(argv=argv):
                data = self.cp(*argv, code=4)
                self.assertIn(str(self.staging), data["message"])
        self.assertEqual(self.env.fake.calls(), [])

    def test_failed_copy(self) -> None:
        """Exit code 6 and a look at the target."""
        self.script(exit=1, stderr="cannot write\n")
        data = self.cp("--in", str(self.source()), "--to", "x", code=6)
        self.assertIn("cannot write", data["stderr"])
        self.assertEqual(data["next"], "cabin1 exec --project t-1 -- ls -la")
        self.assertEqual(self.markers(), [])

    def test_copy_out_over_the_limit(self) -> None:
        """The transfer is ended while it streams, and nothing is written."""
        configure(self.env, copy_out_max_bytes=20_000, exec_timeout_s=20)
        self.staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The replaced sbx goes on for ever: only ending it lets the command end.
        self.script(stdout="x" * 500_000, hang=True)
        began = time.monotonic()
        data = self.cp("--out", "a", "--to", "got", code=8)
        self.assertLess(time.monotonic() - began, 18)
        self.assertEqual(data["changed"], "no", data)
        self.assertIn("copy_out_max_bytes", data["message"])
        self.assertIn("20000", data["message"])
        self.assertEqual(data["next"], "cabin1 exec --project t-1 -- ls -la")
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertIs(data["cleanup_pending"], False)
        self.assertEqual(self.stops(), 0)
        self.assertEqual(self.markers(), [])
        self.env.settle()

    def test_killed_caller(self) -> None:
        """The marker leads to a pending stop."""
        source = str(self.source())
        self.env.run(
            "cp", "--project", PROJECT, "--in", source, "--to", "x", stop_at="rename"
        )
        self.assertEqual(len(self.markers()), 1)
        with self.held(contract.Lock.JOB):
            data = self.cp("--in", source, "--to", "x")
            self.assertIs(data["cleanup_pending"], True)
        self.assertIs(self.cp("--in", source, "--to", "x")["cleanup_pending"], False)
        self.assertEqual(self.stops(), 1)


class ConfinementTest(CommandHost):
    """The host side of ``cp`` is only in the staging folder of the project."""

    def refused_outright(self, *argv: str) -> None:
        """Exit code 8 with the folder named, and nothing done."""
        data = self.cp(*argv, code=8)
        self.assertEqual(data["changed"], "no")
        self.assertIn(str(self.staging), data["message"])
        self.assertEqual(self.env.fake.calls(), [])

    def both_directions(self, host: str) -> None:
        """Refuse a host path as a source and as a destination."""
        with self.subTest(host=host, direction="in"):
            self.refused_outright("--in", host, "--to", "x")
        with self.subTest(host=host, direction="out"):
            self.refused_outright("--out", "x", "--to", host)

    def test_paths_outside(self) -> None:
        """Absolute paths elsewhere, ``..``, case variants and other projects."""
        secret = self.secret()
        self.source()
        folder = str(self.staging)
        other = contract.paths().staging("t-2")
        for host in (
            str(secret),
            str(self.env.tmp / "new"),
            "/etc/hosts",
            "../project.json",
            "a/../../project.json",
            "..",
            f"{folder}/../project.json",
            f"{folder}-beside/a",
            str(other / "a"),
            folder.replace("/projects/", "/PROJECTS/") + "/in.txt",
            folder.replace("/staging", "/Staging") + "/in.txt",
            "",
        ):
            self.both_directions(host)
        self.assertEqual(secret.read_text("utf-8"), "secret-of-the-owner\n")
        self.assertFalse((self.env.tmp / "new").exists())

    def test_links_that_lead_outside(self) -> None:
        """Symbolic and hard links, to files and to folders."""
        secret = self.secret()
        self.source()
        (self.staging / "soft").symlink_to(secret)
        (self.staging / "dir").symlink_to(self.env.tmp)
        os.link(secret, self.staging / "hard")
        (self.staging / "tree").mkdir()
        os.link(secret, self.staging / "tree" / "hard")
        for host in ("soft", "dir/secret", "dir/new", "hard"):
            self.both_directions(host)
        self.refused_outright("--in", "dir", "--to", "x")
        self.refused_outright("--in", "tree", "--to", "x")
        # A folder as destination takes the name of the source; here a link.
        (self.staging / "into").mkdir()
        (self.staging / "into" / "x").symlink_to(secret)
        self.refused_outright("--out", "x", "--to", "into")
        self.assertEqual(secret.read_text("utf-8"), "secret-of-the-owner\n")
        self.assertFalse((self.env.tmp / "new").exists())

    def test_the_staging_folder_is_a_link(self) -> None:
        """A link in the place of the folder itself is not followed."""
        self.secret()
        self.staging.symlink_to(self.env.tmp)
        self.both_directions("secret")
        self.both_directions(str(self.staging / "secret"))

    def test_the_whole_folder(self) -> None:
        """Staging itself takes a file, but no folder replaces it."""
        self.source()
        data = self.cp("--in", str(self.staging), "--to", "d")
        self.assertEqual(data["files"], ["d/in.txt"])
        self.script(stdout=sent_back("x", folder=True))
        self.cp("--out", "d", "--to", ".", code=5)
        data = self.cp("--out", "d", "--to", "new")
        self.assertEqual(
            (data["files"], data["path"]), (["a"], str(self.staging / "new"))
        )
        self.assertEqual(
            sorted(p.name for p in self.staging.iterdir()), ["in.txt", "new"]
        )

    def test_the_folder_is_created_when_needed(self) -> None:
        """For the owner only, and only for a project that exists."""
        self.assertFalse(self.staging.exists())
        data = self.cp("--in", "in.txt", "--to", "x", code=4)
        self.assertIn(str(self.staging), data["message"])
        self.assertEqual(self.staging.stat().st_mode & 0o777, 0o700)
        self.run_cabin1("cp", "--project", "t-none", "--in", "a", "--to", "x", code=4)
        self.assertFalse(contract.paths().project("t-none").exists())

    def test_the_result_says_where(self) -> None:
        """A copy in names the folder; a copy out names what was written."""
        data = self.cp("--in", str(self.source()), "--to", "d/new.txt")
        self.assertEqual(
            (data["staging"], data["path"]), (str(self.staging), "d/new.txt")
        )
        self.script(stdout=sent_back("from-the-sandbox\n"))
        data = self.cp("--out", "b.txt", "--to", ".")
        self.assertEqual(data["files"], ["b.txt"])
        self.assertEqual(data["path"], str(self.staging / "b.txt"))
        data = self.cp("--out", "b.txt", "--to", str(self.staging / "c.txt"))
        self.assertEqual(data["path"], str(self.staging / "c.txt"))
        for name in ("b.txt", "c.txt"):
            text = (self.staging / name).read_text("utf-8")
            self.assertEqual(text, "from-the-sandbox\n")


class SwapTest(CommandHost):
    """A path that is changed after the check does not lead outside."""

    def swapped(
        self, argv: tuple[str, ...], step: str, swap: Callable[[], object]
    ) -> None:
        """Run ``cp``, change the host while it waits at a step; expect 8."""
        running = self.env.start("cp", "--project", PROJECT, *argv, pause_at=step)
        running.wait_until_paused()
        swap()
        running.release()
        result = running.finish()
        self.assertEqual(result.code, 8, f"{result.stdout}\n{result.stderr}")
        self.assertIn(str(self.staging), result.data["message"])
        for call in self.env.fake.calls():
            self.assertNotIn("secret-of-the-owner", call.get("stdin") or "")

    def replace(self, path: Path, make: Callable[[Path], object]) -> None:
        """Put something else where a file or folder was."""
        path.rename(path.with_name(f"{path.name}-old"))
        make(path)

    def test_a_source_becomes_a_link(self) -> None:
        """The file, a folder above it, or a link of a folder that is sent."""
        secret = self.secret()

        def soft(path: Path) -> None:
            path.symlink_to(secret)

        def hard(path: Path) -> None:
            os.link(secret, path)

        def elsewhere(path: Path) -> None:
            path.symlink_to(self.env.tmp)

        # The file to create, the source to copy, what is changed, and how.
        for made, source, changed, make in (
            ("a", "a", "a", soft),
            ("b", "b", "b", hard),
            ("c/secret", "c/secret", "c", elsewhere),
            ("d/secret", "d", "d/secret", soft),
            ("e/secret", "e", "e/secret", hard),
            ("f/sub/secret", "f", "f/sub", elsewhere),
        ):
            with self.subTest(made=made, make=make.__name__):
                self.source(made)
                self.swapped(
                    ("--in", source, "--to", "x"),
                    "marker",
                    functools.partial(self.replace, self.staging / changed, make),
                )

    def test_a_destination_becomes_a_link(self) -> None:
        """What came out of the sandbox is not written through it."""
        secret = self.secret()
        self.source("d/keep")
        self.script(stdout=sent_back("from-the-sandbox\n"))
        folder = self.staging / "d"
        self.swapped(
            ("--out", "a", "--to", "d/secret"),
            "rename",
            functools.partial(
                self.replace, folder, lambda p: p.symlink_to(self.env.tmp)
            ),
        )
        self.assertEqual(secret.read_text("utf-8"), "secret-of-the-owner\n")
        self.source("f")
        self.swapped(
            ("--out", "a", "--to", "f"),
            "rename",
            functools.partial(
                self.replace, self.staging / "f", lambda p: os.link(secret, p)
            ),
        )
        self.assertEqual(secret.read_text("utf-8"), "secret-of-the-owner\n")
        self.assertEqual(os.stat(secret).st_nlink, 2)


if __name__ == "__main__":
    unittest.main()
