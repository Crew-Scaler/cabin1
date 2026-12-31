"""Tests of ``backup``, ``backup prune``, recovery points and retention (unit D3).

The replaced sbx runs nothing inside a sandbox. So ``Sbx.run`` is replaced by one
that runs the command of the sandbox on the host, in a folder that stands for the
project. Run with a cabin1 command line, this file is cabin1 with that change, and
its worker is this file as well, so that commands can be killed at a step.
"""

# One test module for each module of a unit, as tests/run.py lists them.
# pylint: disable=too-many-lines
from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess  # nosec B404  # runs the sandbox side scripts
import sys
import tarfile
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, BinaryIO
from unittest import mock

from kit import clock as kit_clock
from kit import env as kit_env
from kit import jsoncheck, processes
from test_execute import PROJECT, SANDBOX, configure, make_project

from cabin1 import (
    backup,
    contract,
    locks,
    manifest,
    operations,
    presence,
    sbx,
    state,
    worker,
)

PROGRAM = Path(__file__).resolve()
ARGV = ("backup", "--project", PROJECT)
STEPS = ("record", "copy", "check", "save")
RECOVERY_STEPS = ("cleanup",)
# A time that every file of a test has, so that two runs give the same archive.
MTIME = 1_700_000_000
# In the folder of the test host: how the sandbox misbehaves.
FAULT = "fault"
# The command of another unit that calls the functions of this one.
OTHER = contract.Command(
    name="rm",
    handler=contract.Stub("D4"),
    lock=contract.Lock.EXCLUSIVE,
    steps=("remove",),
    options=(),
    example=(),
)


# pylint: disable-next=too-many-arguments  # those of ``Sbx.run``, and two
def local_run(
    box: Path,
    name: str,
    argv: Sequence[str],
    *,
    timeout_s: float,
    stdin: bytes | BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    prelude: str = "",
) -> sbx.Completed:
    """Run what would run in the sandbox, in the folder ``box``."""
    wrapped = (name, argv[0], argv[3]) == (SANDBOX, "timeout", "python3")
    if not wrapped or timeout_s <= float(argv[2]):
        raise AssertionError(f"not a script under a time limit: {name} {argv[:4]}")
    inner = [sys.executable, *argv[4:]]
    if prelude:
        at = inner.index("-c") + 1
        inner[at] = prelude + inner[at]
    if stdin is None:
        given = b""
    else:
        given = stdin if isinstance(stdin, bytes) else stdin.read()
    done = subprocess.run(  # nosec B603  # the scripts of this unit
        inner, cwd=box, input=given, capture_output=True, timeout=60, check=False
    )
    out = done.stdout
    if stdout is not None:
        stdout.write(out)
        out = b""
    return sbx.Completed(done.returncode, out, done.stderr)


def _as_worker() -> list[str]:
    return [sys.executable, str(PROGRAM), "--worker"]


def program_run(name: str, argv: Sequence[str], **options: Any) -> sbx.Completed:
    """``Sbx.run`` of the cabin1 under test."""
    root = contract.state_root().parent
    fault = root / FAULT
    if fault.exists() and fault.read_text("utf-8") == "garbage":
        options["stdout"].write(b"not an archive")
        return sbx.Completed(0)
    return local_run(root / "box", name, argv, **options)


def program(argv: list[str]) -> int:
    """Run as cabin1, or as its worker."""
    setattr(sbx.Sbx, "run", staticmethod(program_run))
    setattr(worker, "_command_line", _as_worker)
    if argv[:1] == ["--worker"]:
        return worker.main([sys.stdin.read()])
    return contract.main(argv)


def settle_times(folder: Path) -> None:
    """Give every entry, and the folder itself, the same time."""
    for path in [folder, *folder.rglob("*")]:
        os.utime(path, (MTIME, MTIME), follow_symlinks=False)


def fill(box: Path) -> None:
    """Make a project with every kind of entry."""
    (box / "src" / "empty").mkdir(parents=True)
    (box / "a.txt").write_text("one\n", "utf-8")
    (box / "src" / "run.sh").write_text("#!/bin/sh\n", "utf-8")
    (box / "src" / "run.sh").chmod(0o755)
    (box / "src" / "shared").write_text("x", "utf-8")
    (box / "src" / "shared").chmod(0o664)
    (box / "link").symlink_to("a.txt")
    (box / "outside").symlink_to("/usr/bin/env")
    os.link(box / "a.txt", box / "src" / "twin")
    for name in ("node_modules/pkg/index.js", "src/__pycache__/m.pyc"):
        (box / name).parent.mkdir(parents=True, exist_ok=True)
        (box / name).write_text("generated", "utf-8")
    # Names that cabin1 uses inside its archive are ordinary names of a project.
    (box / "cabin1").mkdir()
    (box / "cabin1" / "skipped.json").write_text("mine", "utf-8")
    (box / "files").write_text("also mine", "utf-8")
    settle_times(box)


def tree(folder: Path) -> dict[str, tuple[str, int, str]]:
    """Describe every entry below a folder."""
    found = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        mode = path.lstat().st_mode & 0o777
        if path.is_symlink():
            found[name] = ("link", 0, os.readlink(path))
        elif path.is_dir():
            found[name] = ("dir", mode, "")
        else:
            found[name] = ("file", mode, path.read_text("utf-8"))
    return found


def kept(folder: Path) -> dict[str, tuple[str, int, str]]:
    """Return what a backup of the folder holds."""
    return {
        name: entry
        for name, entry in tree(folder).items()
        if not {"node_modules", "__pycache__"} & set(name.split("/"))
    }


def member(name: str, kind: bytes = tarfile.REGTYPE, link: str = "") -> tarfile.TarInfo:
    """Return one member of an archive."""
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, link
    return info


def add_record(
    origin: str, hour: int, content: bytes = b"tar", project: str = PROJECT
) -> str:
    """Write a backup by hand; ``hour`` orders them."""
    item = f"202601{hour:08d}-{origin[:4]}"
    path = contract.paths().backup(project, item)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(content)
    record = contract.BackupRecord(
        format=contract.FORMAT,
        id=item,
        project=project,
        sandbox_id="s",
        created_at=f"2026-01-01T{hour:02d}:00:00Z",
        origin=origin,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        skipped=[],
        settings={},
        seed=None,
    )
    state.write_record(contract.paths().backup_record(project, item), record)
    return item


def backup_files() -> list[str]:
    """Return the names in the backups folder, without previous copies."""
    folder = contract.paths().project(PROJECT) / "backups"
    if not folder.is_dir():
        return []
    return sorted(
        p.name for p in folder.iterdir() if not p.name.endswith((".prev", ".lock"))
    )


def stored() -> list[str]:
    """Return the IDs that have a tar file."""
    return [name[:-4] for name in backup_files() if name.endswith(".tar")]


class Box(unittest.TestCase):
    """A host with one project, whose sandbox is a folder of the host."""

    def setUp(self) -> None:
        self.env = self.make_env()
        self.box = self.env.root / "box"
        self.calls: list[list[str]] = []
        self.prelude = ""
        self.answers: list[Callable[..., sbx.Completed] | None] = []
        self.patch(contract, "state_root", lambda: self.env.state)
        self.patch(contract, "CLOCK", kit_clock.OffsetClock(self.env.clock.path))
        self.patch(sbx.Sbx, "run", self.run_inside)
        self.patch(worker, "_command_line", _as_worker)
        self.environ()
        self.addCleanup(self.reap)

    def reap(self) -> None:
        """Wait for the workers that this process started, and reap them."""
        for process in getattr(worker, "_STARTED", []):
            process.wait(timeout=60)
        getattr(worker, "_STARTED", []).clear()
        self.env.settle()

    def make_env(self) -> kit_env.Env:
        """Return a host with a project and a filled project folder."""
        made = kit_env.Env(program=PROGRAM)
        self.addCleanup(made.close)
        with mock.patch.object(contract, "state_root", lambda: made.state):
            make_project(made)
        (made.root / "box").mkdir()
        fill(made.root / "box")
        return made

    def environ(self, pause_at: str = "", pause_dir: str = "") -> None:
        """Set the environment of this process to that of a cabin1 process."""
        values = self.env.environ(pause_at=pause_at, pause_dir=pause_dir)
        # tempfile keeps the first folder it is told of, also after the test.
        del values["TMPDIR"]
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def patch(self, target: Any, name: str, value: Any, **options: Any) -> None:
        """Replace an attribute until the test ends."""
        patcher = mock.patch.object(target, name, value, **options)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_inside(
        self, name: str, argv: Sequence[str], **options: Any
    ) -> sbx.Completed:
        """Stand in for ``Sbx.run``; ``answers`` replace the first calls."""
        self.calls.append(list(argv))
        answer = self.answers.pop(0) if self.answers else None
        if answer:
            return answer(name, argv, **options)
        return local_run(self.box, name, argv, prelude=self.prelude, **options)

    def send_back(self, content: bytes) -> None:
        """Let the next call of the sandbox write these bytes."""

        def answer(_name: str, _argv: Sequence[str], **options: Any) -> sbx.Completed:
            options["stdout"].write(content)
            return sbx.Completed(0)

        self.answers.append(answer)

    def context(self) -> contract.Context:
        """Return the context of a command of another unit."""
        return contract.Context(OTHER, {"project": PROJECT, "wait": 1})

    def create(self, origin: str = "agent") -> contract.BackupRecord:
        """Make a backup as another unit does."""
        return backup.create(self.context(), PROJECT, origin)

    def latest(self) -> contract.BackupRecord | None:
        """Return the newest backup."""
        return backup.latest(PROJECT, [])

    def refused(
        self, call: Callable[[], object], code: contract.Exit
    ) -> contract.CabinError:
        """Return the error that the call raises."""
        with self.assertRaises(contract.CabinError) as caught:
            call()
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        return caught.exception

    def tar_of(self, record: contract.BackupRecord) -> Path:
        """Return the file of a backup."""
        return contract.paths().backup(PROJECT, record["id"])

    def damage(self, record: contract.BackupRecord) -> None:
        """Change one byte of a backup."""
        path = self.tar_of(record)
        content = bytearray(path.read_bytes())
        content[len(content) // 2] ^= 1
        path.write_bytes(bytes(content))

    def status(self) -> str:
        """Return the status of the sandbox."""
        return str(self.env.fake.sandboxes()[SANDBOX]["status"])

    def seed(self, *paths: str) -> None:
        """Record a seed manifest that tracks these paths."""
        items = tuple(
            manifest.Item(
                path,
                "100644",
                "0" * 40,
                "excluded" if manifest.is_excluded(path, ["node_modules"]) else "",
            )
            for path in paths
        )
        found = manifest.Manifest("repo", "main", "1" * 40, items)
        manifest.save(PROJECT, found)

    def project_record(self, **changes: Any) -> None:
        """Change the project record."""
        record = state.load_project(PROJECT, [])
        if record is None:
            self.fail("there is no project record")
        record.update(changes)  # type: ignore[typeddict-item]
        state.save_project(record)

    def empty_box(self) -> None:
        """Make the sandbox a new, empty one."""
        shutil.rmtree(self.box)
        self.box.mkdir()

    def stages(self) -> list[str]:
        """Return what a restore left beside the project folder."""
        return [p.name for p in self.env.root.glob(".cabin1-*")]


class CreateTest(Box):
    """A complete backup, or none."""

    def test_record_and_file(self) -> None:
        """The record says size, checksum, what was left out and the settings."""
        self.project_record(seed={"repo": "r", "ref": "main", "commit": "1" * 40})
        # ``seed`` saves the manifest before it records the seed.
        manifest.save(PROJECT, manifest.Manifest("r", "main", "1" * 40, ()))
        made = self.create("published")
        content = self.tar_of(made).read_bytes()
        self.assertEqual(made["size"], len(content))
        self.assertEqual(made["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(made["skipped"], ["node_modules/", "src/__pycache__/"])
        self.assertEqual(
            (made["origin"], made["project"], made["sandbox_id"]),
            ("published", PROJECT, self.sandbox_id()),
        )
        self.assertEqual(
            (made["settings"]["cpus"], made["settings"]["disk_gib"]), (2, 20)
        )
        self.assertEqual(made["seed"], {"repo": "r", "ref": "main", "commit": "1" * 40})
        path = contract.paths().backup_record(PROJECT, made["id"])
        self.assertEqual(state.read_record(path, []), made)
        self.assertEqual(backup_files(), [f"{made['id']}.json", f"{made['id']}.tar"])
        self.assertEqual(os.stat(self.tar_of(made)).st_mode & 0o077, 0)

    def sandbox_id(self) -> str:
        """Return the ID of the sandbox."""
        return str(self.env.fake.sandboxes()[SANDBOX]["id"])

    def test_excluded_folders_are_not_read(self) -> None:
        """Nothing of a generated folder is in the file."""
        made = self.create()
        with tarfile.open(self.tar_of(made)) as archive:
            names = archive.getnames()
        self.assertFalse([n for n in names if "node_modules" in n or "pyc" in n])

    def test_bad_origin(self) -> None:
        """Only the four origins exist."""
        with self.assertRaises(ValueError):
            self.create("other")

    def test_a_blocked_sandbox_is_not_started(self) -> None:
        """Exit code 8, no command in the sandbox and no file."""
        self.env.fake.add_rule(None, "example.com:443")
        self.env.fake.set_sandbox(SANDBOX, status="stopped")
        self.refused(self.create, contract.Exit.REFUSED)
        self.assertEqual((self.calls, self.status()), ([], "stopped"))
        self.assertEqual(backup_files(), [])

    def test_a_stopped_sandbox_is_started(self) -> None:
        """A backup of a stopped, allowed sandbox works."""
        self.env.fake.set_sandbox(SANDBOX, status="stopped")
        self.create()
        self.assertEqual(self.status(), "running")

    def test_no_place(self) -> None:
        """Exit code 5 when no more sandboxes may run."""
        configure(self.env, max_running=2)
        self.env.fake.add_sandbox("cabin1-t-2")
        self.env.fake.add_sandbox("cabin1-t-3")
        self.env.fake.set_sandbox(SANDBOX, status="stopped")
        self.refused(self.create, contract.Exit.CONFLICT)
        self.assertEqual(backup_files(), [])

    def change_while_read(self, how: str) -> str:
        """Return code that changes ``a.txt`` while the sandbox reads it."""
        return (
            "import tarfile\n"
            "_add = tarfile.TarFile.addfile\n"
            "def _changing(self, info, fileobj=None):\n"
            "    named = info.name == 'files/a.txt'\n"
            f"    if named and {how!r} == 'shrink':\n"
            "        open('a.txt', 'w').close()\n"
            "    _add(self, info, fileobj)\n"
            f"    if named and {how!r} == 'grow':\n"
            "        with open('a.txt', 'a') as handle:\n"
            "            handle.write('more')\n"
            "tarfile.TarFile.addfile = _changing\n"
        )

    def test_files_that_change_while_read(self) -> None:
        """The sandbox is stopped and the backup repeated once, then given up."""
        for how in ("grow", "shrink"):
            with self.subTest(how=how):
                self.calls.clear()
                (self.box / "a.txt").write_text("one\n", "utf-8")
                self.prelude = self.change_while_read(how)
                error = self.refused(self.create, contract.Exit.TEMPORARY)
                self.assertTrue(error.retryable)
                self.assertEqual(len(self.calls), 2)
                self.assertEqual(backup_files(), [])

    def test_the_second_attempt_succeeds(self) -> None:
        """One change while reading is not an error."""

        def changing(name: str, argv: Sequence[str], **options: Any) -> sbx.Completed:
            done = local_run(
                self.box,
                name,
                argv,
                prelude=self.change_while_read("grow"),
                **options,
            )
            return done

        self.answers.append(changing)
        made = self.create()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(made["size"], self.tar_of(made).stat().st_size)
        stops = [c for c in self.env.fake.calls() if c["argv"][0] == "stop"]
        self.assertEqual(len(stops), 1)

    def good_stream(self) -> bytes:
        """Return what the sandbox sends for this project."""
        sent: list[bytes] = []

        def record(name: str, argv: Sequence[str], **options: Any) -> sbx.Completed:
            content = io.BytesIO()
            done = local_run(self.box, name, argv, **{**options, "stdout": content})
            sent.append(content.getvalue())
            options["stdout"].write(content.getvalue())
            return done

        self.answers.append(record)
        made = self.create()
        self.tar_of(made).unlink()
        contract.paths().backup_record(PROJECT, made["id"]).unlink()
        return sent[0]

    def test_bad_archives_are_refused(self) -> None:
        """What is not a complete project from the sandbox is never kept."""

        def archive(*names: str, skipped: bool = True, link: str = "") -> bytes:
            content = io.BytesIO()
            with tarfile.open(fileobj=content, mode="w") as out:
                top = tarfile.TarInfo("files")
                top.type = tarfile.DIRTYPE
                out.addfile(top)
                for name in names:
                    info = tarfile.TarInfo(name)
                    if link:
                        info.type, info.linkname = tarfile.LNKTYPE, link
                    out.addfile(info)
                if skipped:
                    info = tarfile.TarInfo("cabin1/skipped.json")
                    info.size = 2
                    out.addfile(info, io.BytesIO(b"[]"))
            return content.getvalue()

        whole = self.good_stream()
        cases = {
            "nothing": b"",
            "not an archive": b"x" * 2048,
            "cut off": whole[:1500],
            "no end member": archive("files/a", skipped=False),
            "outside": archive("../a"),
            "outside files": archive("files/../a"),
            "a second seed manifest": archive("cabin1/seed.json"),
            "a link to nowhere": archive("files/a", link="files/none"),
        }
        for what, content in cases.items():
            with self.subTest(what=what):
                self.send_back(content)
                self.refused(self.create, contract.Exit.COMMAND_FAILED)
                self.assertEqual(backup_files(), [])
        self.send_back(archive("files/a"))
        self.create()

    def test_a_failed_command(self) -> None:
        """A file that cannot be read fails the backup."""
        (self.box / "a.txt").chmod(0)
        self.addCleanup((self.box / "a.txt").chmod, 0o644)
        self.refused(self.create, contract.Exit.COMMAND_FAILED)
        self.assertEqual(backup_files(), [])

    def test_a_failed_backup_changes_nothing(self) -> None:
        """So that ``rm`` can say that nothing was changed when it stops."""
        self.send_back(b"not an archive")
        ctx = self.context()
        self.refused(
            lambda: backup.create(ctx, PROJECT, "automatic"),
            contract.Exit.COMMAND_FAILED,
        )
        self.assertIs(ctx.changed, contract.Changed.NO)

    def test_larger_than_the_limit(self) -> None:
        """A backup has its own limit; past it nothing is kept."""
        self.patch(backup, "_max_bytes", lambda _record: 1000, create=True)
        error = self.refused(self.create, contract.Exit.REFUSED)
        self.assertIn("1000", error.message)
        self.assertEqual(backup_files(), [])

    def test_the_limit_is_not_that_of_copy_out(self) -> None:
        """``copy_out_max_bytes`` does not limit a backup."""
        configure(self.env, copy_out_max_bytes=100)
        self.create()

    def test_disk_full(self) -> None:
        """Exit code 3 and no partial file."""

        def full(*_args: Any, **_options: Any) -> sbx.Completed:
            raise OSError(errno.ENOSPC, "No space left on device")

        self.answers.append(full)
        self.refused(self.create, contract.Exit.PREREQUISITE)
        self.assertEqual(backup_files(), [])

    def test_interrupted_attempt(self) -> None:
        """What an interrupted attempt left is removed, older backups are kept."""
        old = add_record("agent", 1)
        half = add_record("agent", 2)
        path = contract.paths().backup(PROJECT, half)
        path.rename(path.with_suffix(".part"))
        made = self.create()
        self.assertEqual(stored(), sorted([old, made["id"]]))
        self.assertFalse([n for n in backup_files() if half in n])

    def test_interrupt_leaves_no_file(self) -> None:
        """A backup that does not end normally keeps nothing."""

        def stop(*_args: Any, **_options: Any) -> sbx.Completed:
            raise KeyboardInterrupt

        self.answers.append(stop)
        with self.assertRaises(KeyboardInterrupt):
            self.create()
        self.assertEqual(backup_files(), [])


class SentTest(Box):
    """What a sandbox sends is not trusted (design 4 and 10)."""

    def sent(self, *members: tarfile.TarInfo, skipped: Sequence[str] = ()) -> bytes:
        """Return what a sandbox could send with these members."""
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode="w", format=tarfile.PAX_FORMAT) as out:
            out.addfile(member("files", tarfile.DIRTYPE))
            for info in members:
                out.addfile(info, io.BytesIO(b"x" * info.size))
            text = json.dumps(list(skipped)).encode()
            end = member("cabin1/skipped.json")
            end.size = len(text)
            out.addfile(end, io.BytesIO(text))
        return content.getvalue()

    def test_sparse_files_are_refused(self) -> None:
        """A declared size is hashed on the host later, however large it is."""
        for size in (1, 10**15):
            with self.subTest(size=size):
                info = member("files/a")
                info.size = 1
                info.pax_headers = {
                    "GNU.sparse.map": "0,1",
                    "GNU.sparse.size": str(size),
                }
                self.send_back(self.sent(info))
                self.refused(self.create, contract.Exit.COMMAND_FAILED)
                self.assertEqual(backup_files(), [])

    def test_what_cannot_be_unpacked_is_refused(self) -> None:
        """A backup that could not be restored is not one (design 10)."""
        link = member("files/d", tarfile.SYMTYPE, "/some/folder")
        plain = member("files/d")
        below = member("files/d/e/x")
        cases = {
            "below a link": (link, below),
            "a link over a folder": (below, link),
            "below a file": (plain, below),
            "a file over a folder": (below, plain),
            "a name twice": (link, plain),
            "a folder over a link": (link, member("files/d", tarfile.DIRTYPE)),
        }
        for what, members in cases.items():
            with self.subTest(what=what):
                self.send_back(self.sent(*members))
                self.refused(self.create, contract.Exit.COMMAND_FAILED)
                self.assertEqual(backup_files(), [])
        folders = (member("files/d", tarfile.DIRTYPE), below)
        self.send_back(self.sent(*folders, member("files/d/link", tarfile.SYMTYPE)))
        self.create()

    def test_implied_folders_count_as_entries(self) -> None:
        """A deep name cannot make the check hold more than the entry limit."""
        configure(self.env, copy_out_max_entries=100)
        self.send_back(self.sent(member("files/" + "d/" * 200 + "x")))
        self.refused(self.create, contract.Exit.REFUSED)
        self.assertEqual(backup_files(), [])

    def test_the_skipped_list_is_capped(self) -> None:
        """What the sandbox says is not stored or returned without a bound."""
        self.seed("zz/node_modules/kept.js")
        names = [f"a/{number:05d}" for number in range(5000)]
        names += ["b" * 100_000, "zz/node_modules/"]
        self.send_back(self.sent(skipped=names))
        ctx = self.context()
        made = backup.create(ctx, PROJECT, "agent")
        self.assertLessEqual(len(made["skipped"]), 1000)
        self.assertLessEqual(max(map(len, made["skipped"])), 1024)
        # A folder with tracked files is not crowded out: ``rm`` warns about it.
        self.assertIn("zz/node_modules/", made["skipped"])
        self.assertIn("5002", " ".join(ctx.warnings))


class LatestCheckTest(Box):
    """The newest backup and its checksum."""

    def test_latest(self) -> None:
        """It has a record and a file; the sum is not read."""
        self.assertIsNone(self.latest())
        add_record("agent", 1)
        second = add_record("seed", 2)
        third = add_record("agent", 3)
        contract.paths().backup(PROJECT, third).unlink()
        contract.paths().backup(PROJECT, second).write_bytes(b"damaged")
        found = self.latest()
        self.assertEqual(found and found["id"], second)

    def test_latest_skips_bad_records(self) -> None:
        """A damaged or wrong record is warned about and not counted."""
        first = add_record("agent", 1)
        second = add_record("agent", 2)
        third = add_record("agent", 3)
        contract.paths().backup_record(PROJECT, third).write_text("{", "utf-8")
        path = contract.paths().backup_record(PROJECT, second)
        path.write_text(json.dumps({"format": 1, "id": second}), "utf-8")
        warnings: list[str] = []
        found = backup.latest(PROJECT, warnings)
        self.assertEqual(found and found["id"], first)
        for item in (second, third):
            self.assertTrue([w for w in warnings if item in w], warnings)
        self.assertFalse([w for w in warnings if first in w], warnings)

    def test_find(self) -> None:
        """One record by its ID, checked like those of ``latest``."""
        first = add_record("agent", 1)
        add_record("agent", 2)
        warnings: list[str] = []
        found = backup.find(PROJECT, first, warnings)
        self.assertEqual(found and found["id"], first)
        for other in ("20260101000000-none", "../x", "", None, 5):
            self.assertIsNone(backup.find(PROJECT, other, warnings), other)
        contract.paths().backup(PROJECT, first).unlink()
        self.assertIsNone(backup.find(PROJECT, first, warnings))
        self.assertEqual(warnings, [])

    def test_find_a_wrong_record(self) -> None:
        """A missing or wrong field: not a backup, and said so."""
        first = add_record("agent", 1)
        path = contract.paths().backup_record(PROJECT, first)
        whole = json.loads(path.read_text("utf-8"))
        cases = [{k: v for k, v in whole.items() if k != name} for name in whole]
        cases += [{**whole, "seed": "x"}, {**whole, "size": "1"}]
        for changed in cases:
            if "format" not in changed:
                continue  # state itself refuses that
            with self.subTest(fields=sorted(changed)):
                path.write_text(json.dumps(changed), "utf-8")
                warnings: list[str] = []
                self.assertIsNone(backup.find(PROJECT, first, warnings))
                self.assertIsNone(backup.latest(PROJECT, warnings))
                self.assertIn(first, " ".join(warnings))

    def test_find_an_unreadable_record(self) -> None:
        """A named record that cannot be read is an error, not an absence."""
        first = add_record("agent", 1)
        contract.paths().backup_record(PROJECT, first).write_text("{", "utf-8")
        with self.assertRaises(state.Damaged):
            backup.find(PROJECT, first, [])

    def create_and_wait(self) -> contract.BackupRecord:
        """Make a backup, then let a minute pass."""
        made = self.create()
        self.env.clock.advance(60)
        return made

    def test_check(self) -> None:
        """A good file passes; a bad one names the previous good backup."""
        first, second, third = (self.create_and_wait() for _ in range(3))
        backup.check(PROJECT, third)
        self.damage(third)
        self.damage(second)
        error = self.refused(
            lambda: backup.check(PROJECT, third), contract.Exit.REFUSED
        )
        self.assertIn(first["id"], error.message)
        self.assertEqual(error.data["previous_good"], first["id"])
        self.tar_of(first).unlink()
        error = self.refused(
            lambda: backup.check(PROJECT, third), contract.Exit.REFUSED
        )
        self.assertIsNone(error.data["previous_good"])
        self.refused(lambda: backup.check(PROJECT, first), contract.Exit.REFUSED)


class UnchangedTest(Box):
    """Comparing the project with a backup."""

    def same(self, record: contract.BackupRecord) -> bool:
        """Compare."""
        return backup.unchanged(self.context(), PROJECT, record)

    def test_unchanged_writes_nothing(self) -> None:
        """No file of the state folder changes and nothing is reported changed."""
        made = self.create()

        def files() -> dict[str, bytes]:
            return {
                str(p): p.read_bytes()
                for p in self.env.state.rglob("*")
                if p.is_file() and not p.name.endswith((".lock", "lock"))
            }

        before = files()
        ctx = self.context()
        self.assertTrue(backup.unchanged(ctx, PROJECT, made))
        self.assertEqual(files(), before)
        self.assertIs(ctx.changed, contract.Changed.NO)

    def test_what_counts(self) -> None:
        """Content, permissions, names and link targets; not times or caches."""
        made = self.create()

        def relink() -> None:
            (self.box / "link").unlink()
            (self.box / "link").symlink_to("files")

        def untwin() -> None:
            (self.box / "src" / "twin").unlink()

        changes: dict[str, Callable[[], object]] = {
            "content": lambda: (self.box / "files").write_text("x", "utf-8"),
            "mode": lambda: (self.box / "src" / "shared").chmod(0o600),
            "new file": lambda: (self.box / "new").write_text("", "utf-8"),
            "new folder": (self.box / "more").mkdir,
            "removed": untwin,
            "link": relink,
        }
        for what, change in changes.items():
            with self.subTest(what=what):
                shutil.rmtree(self.box)
                self.box.mkdir()
                fill(self.box)
                self.assertTrue(self.same(made))
                change()
                self.assertFalse(self.same(made))
        shutil.rmtree(self.box)
        self.box.mkdir()
        fill(self.box)
        os.utime(self.box / "a.txt", (1, 1))
        (self.box / "node_modules" / "more.js").write_text("x", "utf-8")
        (self.box / "src" / "__pycache__" / "m.pyc").unlink()
        self.assertTrue(self.same(made))

    def test_tracked_files_in_excluded_folders_count(self) -> None:
        """A change of one of them is a change."""
        self.seed("node_modules/pkg/index.js")
        made = self.create()
        self.assertTrue(self.same(made))
        (self.box / "node_modules" / "pkg" / "index.js").write_text("x", "utf-8")
        self.assertFalse(self.same(made))

    def test_a_damaged_backup_equals_nothing(self) -> None:
        """So that a new one is made."""
        made = self.create()
        self.damage(made)
        self.assertFalse(self.same(made))


class RestoreTest(Box):
    """Putting a backup into an empty sandbox."""

    def restore(self, record: contract.BackupRecord) -> None:
        """Restore."""
        backup.restore_files(self.context(), PROJECT, record)

    def test_round_trip(self) -> None:
        """Files, modes, links and empty folders; the seed manifest returns."""
        self.seed("a.txt", "node_modules/pkg/index.js")
        (self.box / "node_modules" / "other.js").write_text("x", "utf-8")
        wanted = kept(self.box)
        for name in (
            "node_modules",
            "node_modules/pkg",
            "node_modules/pkg/index.js",
        ):
            wanted[name] = tree(self.box)[name]
        seeded = manifest.load(PROJECT, [])
        made = self.create()
        contract.paths().seed_manifest(PROJECT).unlink()
        self.empty_box()
        self.restore(made)
        self.assertEqual(tree(self.box), wanted)
        self.assertEqual(manifest.load(PROJECT, []), seeded)
        self.assertEqual(self.stages(), [])

    def test_without_a_seed_manifest(self) -> None:
        """Nothing is written on the host then."""
        made = self.create()
        self.empty_box()
        self.restore(made)
        self.assertEqual(tree(self.box), kept(self.env_copy()))
        self.assertIsNone(manifest.load(PROJECT, []))

    def env_copy(self) -> Path:
        """Return a second copy of the project as it was filled."""
        other = self.env.root / "other"
        other.mkdir()
        fill(other)
        return other

    def test_a_project_that_is_not_empty(self) -> None:
        """Exit code 5 and nothing is written over."""
        made = self.create()
        (self.box / "a.txt").write_text("newer", "utf-8")
        self.refused(lambda: self.restore(made), contract.Exit.CONFLICT)
        self.assertEqual((self.box / "a.txt").read_text("utf-8"), "newer")
        self.assertEqual(self.stages(), [])

    def test_repeating_a_finished_restore(self) -> None:
        """A project that equals the backup is restored already."""
        made = self.create()
        self.empty_box()
        self.restore(made)
        before = tree(self.box)
        self.restore(made)
        self.assertEqual(tree(self.box), before)

    def test_a_damaged_backup(self) -> None:
        """The checksum is checked before anything is sent."""
        made = self.create()
        self.damage(made)
        self.empty_box()
        self.calls.clear()
        self.refused(lambda: self.restore(made), contract.Exit.REFUSED)
        self.assertEqual((self.calls, tree(self.box)), ([], {}))

    def test_an_interrupted_restore(self) -> None:
        """The project stays empty; the repeat removes what was left."""
        made = self.create()
        self.empty_box()

        def cut(name: str, argv: Sequence[str], **options: Any) -> sbx.Completed:
            half = options["stdin"].read()[:4000]
            return local_run(self.box, name, argv, **{**options, "stdin": half})

        self.answers.append(cut)
        self.refused(lambda: self.restore(made), contract.Exit.COMMAND_FAILED)
        self.assertEqual(tree(self.box), {})
        (self.env.root / ".cabin1-restore-old").mkdir()
        self.restore(made)
        self.assertEqual(self.stages(), [])
        self.assertIn("a.txt", tree(self.box))


class RetentionTest(Box):
    """What a new backup removes (design 10, D-6)."""

    def test_limits_of_each_origin(self) -> None:
        """Five agent and five automatic ones, the last seed and publication."""
        seeds = [add_record("seed", h) for h in (0, 1)]
        published = [add_record("published", h) for h in (2, 3)]
        agents = [add_record("agent", h) for h in range(4, 11)]
        automatic = [add_record("automatic", h) for h in range(11, 17)]
        made = self.create("agent")
        self.assertEqual(
            stored(),
            sorted([seeds[1], published[1], *agents[3:], *automatic[1:], made["id"]]),
        )
        self.assertFalse([n for n in backup_files() if agents[0] in n])

    def interrupted(self, **data: Any) -> None:
        """Leave an unfinished operation record."""
        ctx = self.context()
        with contextlib.suppress(RuntimeError):
            with operations.operation(ctx, PROJECT, SANDBOX, None) as operation:
                operation.note(**data)
                raise RuntimeError("interrupted")

    def test_a_noted_backup_is_kept(self) -> None:
        """One that an unfinished operation needs is never removed."""
        agents = [add_record("agent", h) for h in range(1, 8)]
        self.interrupted(backup=agents[0])
        made = self.create()
        self.assertEqual(stored(), sorted([agents[0], *agents[3:], made["id"]]))

    def test_an_unreadable_operation_record(self) -> None:
        """What it needs is not known, so nothing is removed."""
        agents = [add_record("agent", h) for h in range(1, 8)]
        path = contract.paths().operation(PROJECT, "broken")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{", "utf-8")
        made = self.create()
        self.assertEqual(stored(), sorted([*agents, made["id"]]))


class RecoveryPointTest(Box):
    """A backup after a command or job (design 10, D-15)."""

    def point(self) -> contract.Context:
        """Call it as ``exec`` would, then wait for what it started."""
        ctx = self.context()
        backup.recovery_point(ctx, PROJECT)
        self.reap()
        return ctx

    def origins(self) -> list[str]:
        """Return the origins of the backups, oldest first."""
        folder = contract.paths().project(PROJECT) / "backups"
        records = [json.loads(p.read_text("utf-8")) for p in folder.glob("*.json")]
        return [r["origin"] for r in sorted(records, key=lambda r: r["created_at"])]

    def jobs(self) -> list[contract.JobRecord]:
        """Return the jobs of the project."""
        return worker.jobs(PROJECT, [])

    def test_the_first(self) -> None:
        """Without any backup one is made."""
        ctx = self.point()
        self.assertEqual((ctx.warnings, self.origins()), ([], ["automatic"]))
        self.assertIs(ctx.changed, contract.Changed.NO)

    def test_recent_backup(self) -> None:
        """Nothing is started within an hour."""
        self.create()
        self.env.clock.advance(3500)
        (self.box / "new").write_text("", "utf-8")
        self.point()
        self.assertEqual((self.origins(), self.jobs()), (["agent"], []))

    def test_old_backup_and_no_change(self) -> None:
        """Unchanged files give no new backup."""
        self.create()
        self.env.clock.advance(3700)
        self.point()
        self.assertEqual(self.origins(), ["agent"])
        self.assertEqual([j["state"] for j in self.jobs()], ["succeeded"])

    def test_old_backup_and_a_change(self) -> None:
        """Changed files are backed up."""
        self.create()
        self.env.clock.advance(3700)
        (self.box / "new").write_text("", "utf-8")
        self.point()
        self.assertEqual(self.origins(), ["agent", "automatic"])

    def test_warnings_of_the_worker(self) -> None:
        """What the worker reports when it starts reaches the command."""

        def start(ctx: contract.Context, *_args: Any, **_options: Any) -> None:
            ctx.warn("An interrupted command was cleaned up.")

        self.patch(worker, "start", start)
        ctx = self.context()
        backup.recovery_point(ctx, PROJECT)
        self.assertEqual(ctx.warnings, ["An interrupted command was cleaned up."])

    def test_in_the_background(self) -> None:
        """The command that asks does not wait for the copy."""
        pause = self.env.root / "paused"
        pause.mkdir()
        self.environ(pause_at="copy", pause_dir=str(pause))
        ctx = self.context()
        backup.recovery_point(ctx, PROJECT)
        self.assertEqual(stored(), [])
        (pause / "release").touch()
        self.reap()
        self.assertEqual(self.origins(), ["automatic"])

    def test_a_busy_project(self) -> None:
        """It is skipped, silently, beside other work and beside a job."""
        holder = contract.Active(id="other", command="exec", deadline=None)
        for mode in (contract.Lock.SHARED, contract.Lock.JOB):
            with self.subTest(mode=mode):
                with locks.project_lock(PROJECT, mode, 0, holder):
                    ctx = self.point()
                self.assertEqual((ctx.warnings, stored(), self.jobs()), ([], [], []))

    def test_it_never_fails_the_command(self) -> None:
        """Whatever goes wrong is only a warning."""
        self.env.fake.on("*", exit=1, stderr="error: broken\n")
        ctx = self.point()
        self.assertEqual(stored(), [])
        self.assertTrue(ctx.warnings)
        with mock.patch.object(worker, "start", side_effect=RuntimeError("boom")):
            ctx = self.point()
        self.assertIn("boom", " ".join(ctx.warnings))
        backup.recovery_point(self.context(), "t-none")

    def test_nearly_full_disk(self) -> None:
        """No data is added below the threshold."""
        configure(self.env, min_free_disk_gib=10**9)
        ctx = self.point()
        self.assertEqual((stored(), self.jobs()), ([], []))
        self.assertTrue(ctx.warnings)


class CommandCase(unittest.TestCase):
    """Real processes."""

    def setUp(self) -> None:
        self.env = self.make_env()
        patcher = mock.patch.object(contract, "state_root", lambda: self.env.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_env(self) -> kit_env.Env:
        """Return a host with a project and a filled project folder."""
        made = kit_env.Env(program=PROGRAM)
        self.addCleanup(made.close)
        with mock.patch.object(contract, "state_root", lambda: made.state):
            make_project(made)
        (made.root / "box").mkdir()
        fill(made.root / "box")
        return made

    def cabin1(self, *argv: str, code: int = 0, stop_at: str = "") -> dict[str, Any]:
        """Run a command, check its JSON and exit code, and return the object."""
        result = self.env.run(*argv, stop_at=stop_at)
        self.env.settle()
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data


class BackupCommandTest(CommandCase):
    """``cabin1 backup``."""

    def test_success(self) -> None:
        """Size, checksum and skipped files; the job shows the same."""
        data = self.cabin1(*ARGV)
        made = data["backup"]
        content = contract.paths().backup(PROJECT, made["id"]).read_bytes()
        self.assertEqual(
            (made["size"], made["sha256"], made["origin"]),
            (len(content), hashlib.sha256(content).hexdigest(), "agent"),
        )
        self.assertEqual(made["skipped"], ["node_modules/", "src/__pycache__/"])
        self.assertEqual(data["changed"], "yes")
        job = self.cabin1("job", "--project", PROJECT, "--id", data["job"], "--json")
        self.assertEqual(job["job"]["state"], "succeeded")
        self.assertEqual(job["job"]["data"]["backup"]["id"], made["id"])
        entries = state.read_audit(PROJECT, [])
        self.assertIn(("backup", 0), [(e["command"], e["exit_code"]) for e in entries])
        self.assertEqual(operations.unfinished(PROJECT, []), [])

    def test_unknown_project(self) -> None:
        """Exit code 4 and no folder for it."""
        self.cabin1("backup", "--project", "t-none", code=4)
        self.assertFalse((self.env.state / "projects" / "t-none").exists())

    def test_blocked_host(self) -> None:
        """Exit code 8 and no backup."""
        self.env.fake.add_rule(None, "example.com:443")
        self.cabin1(*ARGV, code=8)
        self.assertEqual(backup_files(), [])

    def test_nearly_full_disk(self) -> None:
        """Exit code 3 before anything starts."""
        configure(self.env, min_free_disk_gib=10**9)
        data = self.cabin1(*ARGV, code=3)
        self.assertEqual((data["changed"], self.env.fake.calls()), ("no", []))

    def test_error_of_the_worker(self) -> None:
        """The error of the backup is that of the command; no record is left."""
        (self.env.root / FAULT).write_text("garbage", "utf-8")
        data = self.cabin1(*ARGV, code=6)
        self.assertIn("archive", data["message"])
        self.assertEqual(backup_files(), [])
        self.assertEqual(operations.unfinished(PROJECT, []), [])

    def test_busy_project(self) -> None:
        """Exit code 5 with what uses the project."""
        holder = contract.Active(id="other", command="exec", deadline=None)
        with locks.project_lock(PROJECT, contract.Lock.SHARED, 0, holder):
            data = self.cabin1(*ARGV, "--wait", "0", code=5)
        self.assertEqual(data["active"]["command"], "exec")

    def test_lost_backup(self) -> None:
        """A killed worker: its file goes, older ones stay, the job is lost."""
        old = add_record("agent", 1)
        data = self.cabin1(*ARGV, code=10, stop_at="check")
        self.assertEqual(data["next"], f"cabin1 backup --project {PROJECT} --json")
        self.assertEqual(stored(), [old])
        self.assertTrue([n for n in backup_files() if n.endswith(".part")])
        self.cabin1("repair", "--project", PROJECT)
        self.assertEqual(backup_files(), [f"{old}.json", f"{old}.tar"])
        jobs = self.cabin1("job", "--project", PROJECT, "--list")["jobs"]
        self.assertEqual([j["state"] for j in jobs], ["lost"])
        self.assertIsNotNone(jobs[0]["ended_at"])
        self.assertEqual(operations.unfinished(PROJECT, []), [])

    def test_repair_removes_what_another_command_left(self) -> None:
        """A file of an interrupted backup inside ``rm`` has no record of it."""
        old = add_record("agent", 1)
        half = add_record("agent", 2)
        path = contract.paths().backup(PROJECT, half)
        path.rename(path.with_suffix(".part"))
        self.cabin1("repair", "--project", PROJECT)
        self.assertEqual(backup_files(), [f"{old}.json", f"{old}.tar"])

    def test_every_step(self) -> None:
        """Stop at every step, repeat, compare (T-43); stop the recovery too."""
        processes.check_interruption(
            self.make_env, ARGV, STEPS, recovery_steps=RECOVERY_STEPS
        )


class PruneCommandTest(CommandCase):
    """``cabin1 backup prune``."""

    PRUNE = ("backup", "prune", "--project", PROJECT)

    def setUp(self) -> None:
        super().setUp()
        self.seed = add_record("seed", 1, b"s")
        self.published = add_record("published", 2, b"p")
        # A stop of the sandbox would count as a change.
        self.env.fake.set_sandbox(SANDBOX, status="stopped")
        self.agents = [add_record("agent", h, b"aa") for h in (3, 4, 5)]
        self.automatic = [add_record("automatic", h, b"aaa") for h in (6, 7)]
        self.all = stored()

    def test_an_agent(self) -> None:
        """Exit code 9 and nothing changed (T-24)."""
        data = self.cabin1(*self.PRUNE, "--keep", "0", code=9)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.assertEqual((stored(), self.env.fake.calls()), (self.all, []))

    def test_presence_is_asked_first(self) -> None:
        """``presence.require`` is called, through the module."""
        refusal = contract.CabinError(
            contract.Exit.APPROVAL, "Not shown.", next=contract.ASK_OWNER
        )
        command = contract.discover().get("backup prune")
        ctx = contract.Context(command, {"project": PROJECT, "keep": 0, "wait": 0})
        with mock.patch.object(presence, "require", side_effect=refusal) as asked:
            with self.assertRaises(contract.CabinError):
                command.handler(ctx)
        asked.assert_called_once()
        self.assertIn(PROJECT, asked.call_args.args[0])
        self.assertEqual((stored(), ctx.changed), (self.all, contract.Changed.NO))

    def test_keep(self) -> None:
        """The seed, the publication and the newest of each kind stay."""
        self.env.owner_present = True
        data = self.cabin1(*self.PRUNE, "--keep", "1")
        removed = [*self.agents[:2], self.automatic[0]]
        self.assertEqual(sorted(data["removed"]), sorted(removed))
        self.assertEqual(data["freed_bytes"], 7)
        left = [self.seed, self.published, self.agents[2], self.automatic[1]]
        self.assertEqual(stored(), sorted(left))
        self.assertEqual(sorted(data["kept"]), sorted(left))
        self.assertEqual(data["changed"], "yes")
        self.assertEqual(operations.unfinished(PROJECT, []), [])
        entries = state.read_audit(PROJECT, [])
        self.assertEqual(entries[-1]["command"], "backup prune")

    def test_default_keeps_the_retention(self) -> None:
        """Without ``--keep`` only the surplus of retention goes."""
        self.env.owner_present = True
        data = self.cabin1(*self.PRUNE)
        self.assertEqual((data["removed"], data["changed"]), ([], "no"))

    def test_the_newest_is_always_kept(self) -> None:
        """A project is never left without a backup."""
        self.env.owner_present = True
        newest = add_record("agent", 20, b"n")
        self.cabin1(*self.PRUNE, "--keep", "0")
        self.assertEqual(stored(), sorted([self.seed, self.published, newest]))

    def test_unknown_and_removed_projects(self) -> None:
        """Exit code 4; the backups of a removed project can be pruned."""
        self.env.owner_present = True
        self.cabin1("backup", "prune", "--project", "t-none", code=4)
        gone = [add_record("agent", h, project="t-2") for h in (1, 2)]
        data = self.cabin1("backup", "prune", "--project", "t-2", "--keep", "1")
        self.assertEqual(data["removed"], [gone[0]])


class CommandsTest(unittest.TestCase):
    """The descriptions of the commands."""

    def test_descriptions(self) -> None:
        """Locks and owner rights are those of the design."""
        registry = contract.discover()
        for name in ("backup", "backup prune"):
            command = registry.get(name)
            lock, owner = contract.DESIGN_COMMANDS[name, None]
            self.assertEqual((command.lock, command.owner_only), (lock, owner))
        self.assertIsNotNone(registry.get("backup").recover)


if __name__ == "__main__":
    sys.exit(program(sys.argv[1:]))
