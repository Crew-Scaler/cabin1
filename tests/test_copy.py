"""Tests of ``cabin1 cp`` and file streaming (unit C7, design 10 "Copying").

The replaced sbx runs nothing inside a sandbox. So the functions that move files
are tested here with ``Sbx.run`` replaced by one that runs the command of the
sandbox on the host, in a folder that stands for the project.
"""

# One test module for each module of a unit, as tests/run.py lists them.
# pylint: disable=too-many-lines
from __future__ import annotations

import contextlib
import errno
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

from test_execute import PROJECT, SANDBOX, Host, configure, recent_backup

from cabin1 import contract, copy, execute, paths, sbx, state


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

    def send_back(self, content: bytes) -> None:
        """Let the sandbox write these bytes."""

        def answer(stdout: BinaryIO | None) -> sbx.Completed:
            if stdout is None:
                self.fail("the output is not redirected")
            stdout.write(content)
            return sbx.Completed(0)

        self.answer = answer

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
        self.send_back(content)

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


def header(
    name: str,
    size: int = 0,
    kind: bytes = tarfile.REGTYPE,
    target: str = "",
) -> bytes:
    """Return one header block, also with a negative size."""
    info = tarfile.TarInfo(name)
    info.size, info.type, info.linkname = size, kind, target
    return info.tobuf(tarfile.GNU_FORMAT)


def pad(body: bytes) -> bytes:
    """Fill the last block of a content."""
    return body + b"\0" * (-len(body) % tarfile.BLOCKSIZE)


def pax(*records: tuple[str, str], kind: bytes = tarfile.XHDTYPE) -> bytes:
    """Return a pax header with these records."""
    body = b""
    for key, value in records:
        tail = f" {key}={value}\n".encode()
        length = len(tail)
        while len(str(length)) + len(tail) != length:
            length = len(str(length)) + len(tail)
        body += str(length).encode() + tail
    return header("h", len(body), kind) + pad(body)


def folder_of(*blocks: bytes, end: bytes = b"\0" * 1024) -> bytes:
    """Return the archive of a folder that has these blocks in it."""
    return header(".", kind=tarfile.DIRTYPE) + b"".join(blocks) + end


def long_names(count: int) -> bytes:
    """Return GNU long-name headers, one after the other."""
    return (header("h", 2, tarfile.GNUTYPE_LONGNAME) + pad(b"f\0")) * count


def sparse_pax(*records: tuple[str, str]) -> bytes:
    """Return a sparse file of one stored byte, described by these records."""
    return pax(*records) + header("f", 1) + pad(b"x")


# What the packing script never writes: a label, the archive and what is said.
ODD = (
    ("negative pax size", pax(("size", "-1536")) + header("f"), "negative size"),
    ("negative header size", header("f", -512), "negative size"),
    ("global header", pax(("k", "v"), kind=tarfile.XGLTYPE) + header("f"), "global"),
    ("large pax header", pax(("comment", "x" * 70_000)) + header("f"), "oversized"),
    (
        "large long name",
        header("h", 70_000, tarfile.GNUTYPE_LONGNAME) + pad(b"f" * 70_000),
        "oversized",
    ),
    ("chained long names", long_names(1500) + header("f"), "repeated"),
    ("two pax headers", pax(("a", "1")) + pax(("a", "1")) + header("f"), "repeated"),
    ("header for nothing", pax(("a", "1")), "describes nothing"),
    ("bad pax record", header("h", 5, tarfile.XHDTYPE) + pad(b"9 a=b"), "pax"),
    ("size that is text", pax(("size", "1e3")) + header("f"), "not a number"),
    ("content of a folder", header("d", 512, tarfile.DIRTYPE), "content"),
    ("old sparse file", header("f", 0, tarfile.GNUTYPE_SPARSE), "sparse"),
    (
        "sparse file 0.0",
        sparse_pax(("GNU.sparse.size", "1"), ("GNU.sparse.offset", "0")),
        "sparse",
    ),
    (
        "sparse file 1.0",
        sparse_pax(("GNU.sparse.major", "1"), ("GNU.sparse.minor", "0")),
        "sparse",
    ),
    (
        "sparse map out of order",
        sparse_pax(("GNU.sparse.map", "5,1,0,1"), ("GNU.sparse.size", "9")),
        "sparse",
    ),
    (
        "sparse map past the end",
        sparse_pax(("GNU.sparse.map", "8,9"), ("GNU.sparse.size", "9")),
        "sparse",
    ),
    (
        "sparse map with a negative number",
        sparse_pax(("GNU.sparse.map", "0,-1"), ("GNU.sparse.size", "9")),
        "negative size",
    ),
    ("damaged header", header("f") + b"j" * 512 + header("g"), "not an archive"),
)


class ExportHost(Local):
    """``receive_files`` of a folder, and what must hold when it is refused."""

    ctx: contract.Context

    def receive(self, content: bytes | None = None, source: str = "d") -> list[str]:
        """Copy out of the sandbox into the new folder ``out``."""
        if content is not None:
            self.send_back(content)
        self.ctx = self.context()
        path = PurePosixPath(source)
        return copy.receive_files(self.ctx, SANDBOX, path, self.host / "out")

    def not_written(
        self, content: bytes, code: contract.Exit, said: str
    ) -> contract.CabinError:
        """Expect a refusal that leaves the host as it was."""
        error = self.refused(lambda: self.receive(content), code)
        self.assertIn(said, error.message)
        self.assertIs(self.ctx.changed, contract.Changed.NO)
        self.assertEqual(self.names(self.host), [])
        return error


def unread() -> contextlib.AbstractContextManager[object]:
    """Fail if ``tarfile`` reads a header: its own checks vary by release."""
    return mock.patch.object(
        tarfile.TarFile, "next", side_effect=AssertionError("tarfile read it")
    )


class HostileArchiveTest(ExportHost):
    """Archives that a sandbox makes up (review B1, B2 and M2)."""

    def test_refused_before_tarfile_reads(self) -> None:
        """Exit code 6 on every release of ``tarfile``."""
        for label, blocks, said in ODD:
            with self.subTest(label), unread():
                content = folder_of(blocks)
                self.not_written(content, contract.Exit.COMMAND_FAILED, said)

    def test_cut_off(self) -> None:
        """Content or the end of the archive is missing."""
        for label, content in (
            ("content", folder_of(header("f", 4096), b"x" * 512, end=b"")),
            ("end", folder_of(header("f"), end=b"")),
            ("half a header", folder_of(header("f")[:100], end=b"")),
        ):
            with self.subTest(label), unread():
                self.not_written(content, contract.Exit.COMMAND_FAILED, "cut-off")

    def test_a_name_that_is_not_utf_8(self) -> None:
        """A Linux name that the host cannot hold."""
        odd = b"\xff".decode("utf-8", "surrogateescape")
        for blocks in (header(odd), header("l", kind=tarfile.SYMTYPE, target=odd)):
            error = self.not_written(folder_of(blocks), contract.Exit.INVALID, "UTF-8")
            error.message.encode("utf-8")
            error.data["problems"][0]["path"].encode("utf-8")

    def test_a_name_too_long_for_the_host(self) -> None:
        """One name of a path holds at most 255 bytes."""
        content = folder_of(pax(("path", "n" * 300)) + header("n"))
        error = self.not_written(content, contract.Exit.INVALID, "255 bytes")
        self.assertLess(len(error.message), 1000)

    def test_a_link_target_that_the_host_refuses(self) -> None:
        """An ``OSError`` while writing is a refusal, with no temporary folder."""
        link = pax(("linkpath", "x/" * 700 + "y")) + header("l", 0, tarfile.SYMTYPE)
        content = folder_of(header("a"), link)
        self.not_written(content, contract.Exit.COMMAND_FAILED, "cannot store")

    def test_a_full_disk(self) -> None:
        """Exit code 3, and neither the folder nor a temporary one stays."""
        content = folder_of(header("a"), header("l", 0, tarfile.SYMTYPE, "a"))
        full = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(os, "symlink", side_effect=full):
            self.not_written(content, contract.Exit.PREREQUISITE, "disk space")

    def test_a_long_name_of_a_single_file(self) -> None:
        """A temporary name must not be longer than the name itself."""
        name = "n" * 250
        self.put(self.box, name, "one")
        self.assertEqual(
            copy.receive_files(self.context(), SANDBOX, PurePosixPath(name), self.host),
            [name],
        )
        self.assertEqual(self.names(self.host), [name])


class CopyOutTreeLimitTest(ExportHost):
    """The limits of the number, depth and length of names (review B3, M1)."""

    def limited(self, **limits: int) -> None:
        """Set limits of the owner."""
        configure(self.env, **limits)

    def over(self, content: bytes, name: str, limit: int) -> None:
        """Exit code 8 with the limit named."""
        error = self.not_written(content, contract.Exit.REFUSED, name)
        self.assertIn(f"({limit}", error.message)
        self.assertEqual(error.next, "cabin1 exec --project t-1 -- ls -la")

    def test_too_many_entries(self) -> None:
        """Empty files count, and reading stops at the limit."""
        self.limited(copy_out_max_entries=5)
        files = [header(f"f{number}") for number in range(5)]
        self.assertEqual(len(self.receive(folder_of(*files))), 5)
        shutil.rmtree(self.host / "out")
        with unread():
            content = folder_of(*files, header("f5"), header("f6"))
            self.over(content, "copy_out_max_entries", 5)

    def test_folders_that_only_a_path_names_count(self) -> None:
        """What would be created counts, not what is listed."""
        self.limited(copy_out_max_entries=5)
        content = folder_of(header("a/b/c/d/e/f"))
        self.over(content, "copy_out_max_entries", 5)

    def test_too_deep(self) -> None:
        """The depth of a path."""
        self.limited(copy_out_max_depth=4)
        self.assertEqual(self.receive(folder_of(header("./a/b/c/d"))), ["a/b/c/d"])
        shutil.rmtree(self.host / "out")
        content = folder_of(header("./a/b/c/d/e"))
        self.over(content, "copy_out_max_depth", 4)

    def test_too_long(self) -> None:
        """The bytes of a path or of a link target."""
        self.limited(copy_out_max_path_bytes=20)
        for blocks in (
            header("abcdefghij/abcdefghij"),
            header("l", 0, tarfile.SYMTYPE, "./" * 11 + "a"),
        ):
            self.over(folder_of(blocks), "copy_out_max_path_bytes", 20)

    def test_the_shipped_limits_take_a_dependency_tree(self) -> None:
        """Deep paths, long names and more than 100000 files are usual."""
        limits = state.load_limits()
        self.assertGreaterEqual(limits.copy_out_max_entries, 200_000)
        self.assertGreaterEqual(limits.copy_out_max_depth, 100)
        self.assertGreaterEqual(limits.copy_out_max_path_bytes, 4096)
        name = "/".join(["node_modules", "@scope", "a-package"] * 20) + "/caf\u00e9.js"
        self.put(self.box, f"d/{name}")
        self.assertEqual(self.receive(), [name])


class IsolationTest(Local):
    """The scripts in the sandbox do not import what the project has."""

    def test_modules_of_the_project_are_not_used(self) -> None:
        """A ``tarfile.py`` in the project folder stays a file."""
        for name in ("tarfile.py", "shutil.py"):
            self.put(self.box, name, "raise SystemExit(99)\n")
        self.put(self.host, "a", "one")
        copy.send_files(self.context(), SANDBOX, self.host, ["a"], PurePosixPath("in"))
        self.assertEqual((self.box / "in" / "a").read_text("utf-8"), "one")
        out = self.host / "out"
        copy.receive_files(self.context(), SANDBOX, PurePosixPath("in"), out)
        self.assertEqual(self.names(out), ["a"])
        for call in self.calls:
            self.assertEqual(call[3:6], ["python3", "-I", "-c"])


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

    def test_copy_out_of_an_odd_archive(self) -> None:
        """A refusal, not an unexpected error: no file and no marker stays."""
        self.staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        for code, content in (
            (6, folder_of(long_names(1500), header("f"))),
            (2, folder_of(pax(("path", "n" * 300)) + header("n"))),
        ):
            with self.subTest(code=code):
                self.script(stdout=content.decode("ascii"))
                data = self.cp("--out", "d", "--to", "got", code=code)
                self.assertEqual(data["changed"], "no", data)
                self.assertEqual(list(self.staging.iterdir()), [])
                self.assertEqual(self.markers(), [])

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


class RecoveryPointTest(CommandHost):
    """A recovery point when ``cp --in`` ends (design 10 "When", D-15)."""

    def setUp(self) -> None:
        super().setUp()
        self.forget_backups()

    def test_after_copy_in(self) -> None:
        """Without a recent backup one is made; the result is as before."""
        data = self.cp("--in", str(self.source()), "--to", "new.txt")
        self.assertEqual((data["files"], data["warnings"]), (["new.txt"], []))
        self.assertEqual(self.origins(), ["automatic"])

    def test_after_a_failed_copy_in(self) -> None:
        """The sandbox may hold a part of it."""
        self.env.fake.on("exec", contains="timeout", exit=1, times=1)
        self.cp("--in", str(self.source()), "--to", "new.txt", code=6)
        self.assertEqual(self.origins(), ["automatic"])

    def test_not_with_a_recent_backup(self) -> None:
        """Less than an hour old: nothing is started."""
        recent_backup(self.env)
        self.cp("--in", str(self.source()), "--to", "new.txt")
        self.assertEqual(self.backup_jobs(), [])

    def test_not_after_copy_out_or_a_refused_copy(self) -> None:
        """``--out`` changes no file of the project; a bad path copies nothing."""
        self.env.fake.on("exec", contains="timeout", exit=1, times=1)
        self.cp("--out", "a.txt", "--to", "a.txt", code=6)
        self.cp("--in", str(self.source()), "--to", "../x", code=2)
        self.assertEqual(self.backup_jobs(), [])


if __name__ == "__main__":
    unittest.main()
