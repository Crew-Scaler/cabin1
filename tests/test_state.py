"""State files, previous copies, format versions, audit log, limits (unit C1)."""

from __future__ import annotations

import json
import os
import stat
import subprocess  # nosec B404  # runs writers that are killed or run together
import sys
import time
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

import kit
from kit import common
from kit.common import SHORT_LIMITS
from kit.env import Env, capture

from cabin1 import contract, state

SHIPPED = contract.Limits.from_json(
    json.loads((kit.REPO / "share/limits.json").read_text("utf-8"))
)
# Contents that are not a state file of any format.
DAMAGE = (
    b"",
    b'{"format": 1, "n"',
    b"[1]",
    b'{"n": 1}',
    b'{"format": "1"}',
    b'{"format": 0}',
    b'{"format": true}',
    b"\xff\xfe",
    b"[" * 100000,
)
NEWER = b'{"format": 2, "n": 9}\n'

WRITER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cabin1 import state
path = Path(sys.argv[2])
print("ready", flush=True)
count = 0
while True:
    count += 1
    state.write_record(path, {"format": 1, "n": count, "fill": "x" * 200000})
"""

APPENDER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cabin1 import contract, state
contract.state_root = lambda: Path(sys.argv[2])
for number in range(40):
    state.audit("exec", sys.argv[3], 0, contract.Changed.YES, {"fill": "x" * 9000})
"""


def record(number: int) -> dict[str, Any]:
    """Return a small state record."""
    return {"format": contract.FORMAT, "n": number}


def project_record(name: str, **changes: Any) -> contract.ProjectRecord:
    """Return a complete project record."""
    fixed: dict[str, Any] = {
        "created_at": "2026-01-01T00:00:00Z",
        "image_digest": "sha256:" + "0" * 64,
    }
    return common.project_record(name, "id-1", **{**fixed, **changes})


def failing_replace(at: int) -> Callable[[Any, Any], None]:
    """Return ``os.replace`` that fails at the given call."""
    real = os.replace
    calls: list[Any] = []

    def replace(source: Any, target: Any) -> None:
        calls.append(target)
        if len(calls) == at:
            raise OSError("interrupted")
        real(source, target)

    return replace


def aside(path: Path) -> list[bytes]:
    """Return the contents of the renamed copies of a state file."""
    return sorted(
        item.read_bytes()
        for item in path.parent.iterdir()
        if item.name.startswith(path.name + ".")
        and (".damaged-" in item.name or ".kept-" in item.name)
    )


def snapshot(folder: Path) -> dict[str, bytes]:
    """Return every file below a folder with its content."""
    return {
        item.relative_to(folder).as_posix(): item.read_bytes()
        for item in folder.rglob("*")
        if item.is_file()
    }


class StateTest(unittest.TestCase):
    """A test with its own state folder."""

    def setUp(self) -> None:
        env = Env()
        self.addCleanup(env.close)
        self.root = env.state
        patch = mock.patch.object(contract, "state_root", lambda: env.state)
        patch.start()
        self.addCleanup(patch.stop)
        self.path = self.root / "projects" / "p" / "jobs" / "j.json"
        self.previous = self.path.with_name("j.json.prev")
        self.warnings: list[str] = []

    def read(self, path: Path | None = None) -> dict[str, Any] | None:
        """Read a state file into ``self.warnings``."""
        return state.read_record(path or self.path, self.warnings)

    def twice(self, path: Path | None = None) -> None:
        """Write two versions, so that a previous copy exists."""
        state.write_record(path or self.path, record(1))
        state.write_record(path or self.path, record(2))


class WriteTest(StateTest):
    """Writing, previous copies and deleting."""

    def test_missing_file_is_none(self) -> None:
        """A file that never existed is not an error."""
        self.assertIsNone(self.read())
        self.path.parent.mkdir(parents=True)
        self.assertIsNone(self.read())
        self.assertEqual(self.warnings, [])

    def test_write_then_read(self) -> None:
        """What was written is read back."""
        state.write_record(self.path, record(1))
        self.assertEqual(self.read(), record(1))
        self.assertEqual(json.loads(self.path.read_bytes()), record(1))

    def test_owner_only(self) -> None:
        """Created folders and files are for the owner only."""
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.twice()
        for folder in (self.path.parent, self.path.parents[1], self.path.parents[2]):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)
        for file in (self.path, self.previous):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600, file)

    def test_one_previous_copy(self) -> None:
        """The copy holds the content before the last write, and no more."""
        for number in (1, 2, 3):
            state.write_record(self.path, record(number))
        self.assertEqual(json.loads(self.previous.read_bytes()), record(2))
        self.assertEqual(
            sorted(item.name for item in self.path.parent.iterdir()),
            ["j.json", "j.json.prev"],
        )

    def test_flushed_and_renamed_over(self) -> None:
        """A new file is flushed and renamed; the old one is not rewritten."""
        state.write_record(self.path, record(1))
        before = self.path.stat().st_ino
        with mock.patch.object(os, "fsync", wraps=os.fsync) as flush:
            state.write_record(self.path, record(2))
        self.assertGreaterEqual(flush.call_count, 2)
        self.assertNotEqual(self.path.stat().st_ino, before)

    def test_interrupted_write_keeps_the_old_record(self) -> None:
        """A write that stops at either rename leaves a readable record."""
        self.twice()
        for fail_at in (1, 2):
            with mock.patch.object(os, "replace", failing_replace(fail_at)):
                with self.assertRaises(OSError):
                    state.write_record(self.path, record(3))
            self.assertEqual(self.read(), record(2))
        self.assertEqual(self.warnings, [])
        self.assertEqual(
            sorted(item.name for item in self.path.parent.iterdir()),
            ["j.json", "j.json.prev"],
        )

    def test_killed_writer_leaves_a_readable_record(self) -> None:
        """``kill -9`` at any moment leaves no unreadable file."""
        state.write_record(self.path, record(0))
        argv = [sys.executable, "-c", WRITER, str(kit.REPO / "lib"), str(self.path)]
        for turn in range(20):
            with subprocess.Popen(  # nosec B603  # fixed program
                argv, stdout=subprocess.PIPE, env={}
            ) as writer:
                assert writer.stdout is not None  # nosec B101
                self.assertEqual(writer.stdout.readline(), b"ready\n")
                time.sleep(0.002 * turn)
                writer.kill()
            found = self.read()
            assert found is not None  # nosec B101
            self.assertIn("n", found)
        self.assertEqual(self.warnings, [])

    def test_record_without_format(self) -> None:
        """Only records of the current format are written."""
        with self.assertRaises(ValueError):
            state.write_record(self.path, {"n": 1})
        with self.assertRaises(ValueError):
            state.write_record(self.path, {"format": 2})
        self.assertFalse(self.path.exists())

    def test_delete(self) -> None:
        """The file and its copy go; a missing file is fine."""
        state.delete_record(self.path)
        self.twice()
        state.delete_record(self.path)
        state.delete_record(self.path)
        self.assertEqual(list(self.path.parent.iterdir()), [])
        self.assertIsNone(self.read())


class DamageTest(StateTest):
    """Damaged files (T-53)."""

    def test_previous_copy_replaces_a_damaged_file(self) -> None:
        """The damaged file is renamed, reported and kept."""
        for content in DAMAGE:
            with self.subTest(content=content[:20]):
                state.delete_record(self.path)
                self.twice()
                self.path.write_bytes(content)
                warnings: list[str] = []
                self.assertEqual(state.read_record(self.path, warnings), record(1))
                self.assertIn("damaged", " ".join(warnings))
                self.assertIn(content, aside(self.path))
                self.assertEqual(json.loads(self.path.read_bytes()), record(1))
                again: list[str] = []
                self.assertEqual(state.read_record(self.path, again), record(1))
                self.assertEqual(again, [])

    def test_missing_file_with_a_previous_copy(self) -> None:
        """The record existed, so its copy is returned and reported."""
        self.twice()
        self.path.unlink()
        self.assertEqual(self.read(), record(1))
        self.assertEqual(len(self.warnings), 1)
        self.assertEqual(json.loads(self.path.read_bytes()), record(1))

    def test_no_readable_copy(self) -> None:
        """It is an error every time, never an unknown record."""
        self.twice()
        self.path.write_bytes(b"{one")
        self.previous.write_bytes(b"{two")
        with self.assertRaises(state.Damaged) as first:
            self.read()
        self.assertEqual(first.exception.code, contract.Exit.PREREQUISITE)
        self.assertEqual(first.exception.changed, contract.Changed.YES)
        self.assertEqual(first.exception.next, contract.ASK_OWNER)
        self.assertEqual(len(self.warnings), 2)
        with self.assertRaises(state.Damaged) as second:
            self.read()
        self.assertIsNone(second.exception.changed)
        self.assertEqual(aside(self.path), [b"{one", b"{two"])

    def test_no_previous_copy(self) -> None:
        """A damaged file that was written once is an error."""
        state.write_record(self.path, record(1))
        self.path.write_bytes(b"{one")
        for _ in range(2):
            with self.assertRaises(state.Damaged):
                self.read()
        self.assertEqual(aside(self.path), [b"{one"])

    def test_write_over_a_damaged_file(self) -> None:
        """The damaged file is kept, and so is the good previous copy."""
        self.twice()
        self.path.write_bytes(b"{one")
        state.write_record(self.path, record(3))
        self.assertEqual(self.read(), record(3))
        self.assertEqual(json.loads(self.previous.read_bytes()), record(1))
        self.assertEqual(aside(self.path), [b"{one"])

    def test_damaged_content_is_never_deleted(self) -> None:
        """Also not by a write over it or by a delete before any read."""
        self.twice()
        self.previous.write_bytes(b"{two")
        state.write_record(self.path, record(3))
        self.assertEqual(json.loads(self.previous.read_bytes()), record(2))
        self.path.write_bytes(b"{one")
        state.delete_record(self.path)
        self.assertIsNone(self.read())
        self.assertEqual(aside(self.path), [b"{one", b"{two"])

    def reports(self, project: str | None = None) -> list[tuple[Any, ...]]:
        """Return project, damaged file and content of the renamed file."""
        found = []
        for entry in state.read_audit(project, self.warnings):
            detail = entry["detail"]
            kept = self.root / Path(detail["file"]).parent / detail["renamed_to"]
            if not kept.exists():  # a later delete keeps it under the same ID
                kept = kept.with_name(kept.name.replace(".damaged-", ".kept-"))
            self.assertEqual(
                (entry["command"], entry["changed"], entry["exit_code"]),
                ("state", "yes", 0),
            )
            found.append((entry["project"], detail["file"], kept.read_bytes()))
        return found

    def test_write_and_delete_report_damage(self) -> None:
        """Without a warnings list, the audit log keeps the report."""
        name = "projects/p/jobs/j.json"
        self.twice()
        state.write_record(self.path, record(3))
        self.assertEqual(self.reports(), [])
        self.previous.write_bytes(b"{two")
        state.write_record(self.path, record(4))
        self.path.write_bytes(b"{one")
        state.write_record(self.path, record(5))
        self.path.write_bytes(b"{three")
        state.delete_record(self.path)
        state.delete_record(self.path)
        self.assertEqual(
            self.reports("p"),
            [
                ("p", name + ".prev", b"{two"),
                ("p", name, b"{one"),
                ("p", name, b"{three"),
            ],
        )
        self.assertEqual(self.warnings, [])

    def test_report_of_a_file_outside_a_project(self) -> None:
        """The entry names no project."""
        path = contract.paths().repos
        self.twice(path)
        path.write_bytes(b"{one")
        state.write_record(path, record(3))
        self.assertEqual(self.reports(), [(None, "repos.json", b"{one")])

    def test_nothing_is_renamed_without_a_report(self) -> None:
        """If the report cannot be written, the damaged file stays in place."""
        self.twice()
        self.path.write_bytes(b"{one")
        for action in (
            lambda: state.write_record(self.path, record(3)),
            lambda: state.delete_record(self.path),
        ):
            with mock.patch.object(state, "audit", side_effect=OSError("full")):
                with self.assertRaises(OSError):
                    action()
            self.assertEqual(self.path.read_bytes(), b"{one")
            self.assertEqual(aside(self.path), [])

    def test_delete_after_damage(self) -> None:
        """A forgotten record is unknown again; the damaged file is kept."""
        state.write_record(self.path, record(1))
        self.path.write_bytes(b"{one")
        with self.assertRaises(state.Damaged):
            self.read()
        state.delete_record(self.path)
        self.assertIsNone(self.read())
        self.assertEqual(aside(self.path), [b"{one"])

    def test_owner_files_are_never_guessed(self) -> None:
        """Configuration, registry and approvals do not use the previous copy."""
        paths = contract.paths()
        for path in (paths.config, paths.repos, paths.approvals / "a.json"):
            with self.subTest(path=path.name):
                self.twice(path)
                copy = path.with_name(path.name + ".prev")
                before = copy.read_bytes()
                path.write_bytes(b"{one")
                for _ in range(2):
                    with self.assertRaises(state.Damaged):
                        self.read(path)
                self.assertFalse(path.exists())
                self.assertEqual(copy.read_bytes(), before)
                self.assertEqual(aside(path), [b"{one"])
                path.write_text(json.dumps(record(5)), "utf-8")
                self.assertEqual(self.read(path), record(5))

    def test_owner_file_that_was_removed(self) -> None:
        """A missing registry with a previous copy is not treated as empty."""
        path = contract.paths().repos
        self.twice(path)
        path.unlink()
        with self.assertRaises(state.Damaged):
            self.read(path)
        self.assertFalse(path.exists())


class NewerFormatTest(StateTest):
    """A file of a newer cabin1 is left unchanged."""

    def refused(self) -> None:
        """Reading, writing and deleting give exit code 3 and change nothing."""
        before = snapshot(self.root)
        for action in (
            self.read,
            lambda: state.write_record(self.path, record(3)),
            lambda: state.delete_record(self.path),
        ):
            with self.assertRaises(contract.CabinError) as caught:
                action()
            self.assertEqual(caught.exception.code, contract.Exit.PREREQUISITE)
            self.assertIn("newer", caught.exception.message)
            self.assertEqual(snapshot(self.root), before)

    def test_newer_file(self) -> None:
        """The previous copy is not used instead."""
        self.twice()
        self.path.write_bytes(NEWER)
        self.refused()

    def test_newer_previous_copy(self) -> None:
        """Neither is a damaged file renamed beside a newer copy."""
        self.twice()
        self.previous.write_bytes(NEWER)
        self.path.write_bytes(b"{one")
        self.refused()


class LimitsTest(StateTest):
    """Shipped limits and the owner configuration."""

    def configure(self, content: Any) -> None:
        """Write the owner configuration."""
        state.write_record(
            contract.paths().config, {"format": contract.FORMAT, **content}
        )

    def test_shipped(self) -> None:
        """Without configuration the shipped limits apply."""
        limits = state.load_limits()
        self.assertEqual(limits, SHIPPED)
        self.assertEqual(
            (limits.cpus, limits.memory_gib, limits.max_running), (2, 4, 3)
        )

    def test_configuration_without_limits(self) -> None:
        """Other settings do not change the limits."""
        self.configure({"other": 1})
        self.assertEqual(state.load_limits(), SHIPPED)

    def test_shipped_values_are_accepted(self) -> None:
        """Every shipped value is allowed in the configuration."""
        data = json.loads((contract.share_dir() / "limits.json").read_text("utf-8"))
        del data["format"]
        self.configure({"limits": data})
        self.assertEqual(state.load_limits(), SHIPPED)

    def test_tighten(self) -> None:
        """Lower limits apply; more free disk space may be asked for."""
        self.configure({"limits": {**SHORT_LIMITS, "cpus": 1, "min_free_disk_gib": 25}})
        limits = state.load_limits()
        self.assertEqual((limits.cpus, limits.min_free_disk_gib), (1, 25))
        for name, value in SHORT_LIMITS.items():
            self.assertEqual(getattr(limits, name), value, name)
        self.assertEqual(limits.memory_gib, SHIPPED.memory_gib)

    def test_cannot_loosen(self) -> None:
        """A looser value has no effect."""
        self.configure(
            {
                "limits": {
                    "cpus": 64,
                    "memory_gib": 64,
                    "max_running": 30,
                    "job_timeout_s": 10**6,
                    "min_free_disk_gib": 0,
                }
            }
        )
        self.assertEqual(state.load_limits(), SHIPPED)

    def test_output_sizes_can_only_be_tightened(self) -> None:
        """The limits of job output and of copying out (design 9)."""
        names = (
            "job_output_max_bytes",
            "copy_out_max_bytes",
            "publish_max_file_bytes",
            "approval_start_s",
            "approval_finish_s",
        )
        self.configure({"limits": {name: 2**50 for name in names}})
        self.assertEqual(state.load_limits(), SHIPPED)
        self.configure({"limits": {name: 1000 for name in names}})
        limits = state.load_limits()
        for name in names:
            self.assertEqual(getattr(limits, name), 1000, name)
        for name in names:
            self.configure({"limits": {name: 0}})
            with self.assertRaises(contract.CabinError):
                state.load_limits()

    def test_invalid_configuration(self) -> None:
        """Unknown names, wrong values and values that lift a limit are refused."""
        cases: tuple[Any, ...] = (
            [],
            {"surprise": 1},
            {"cpus": "1"},
            {"cpus": True},
            {"cpus": 1.5},
            {"cpus": -1},
            {"cpus": 0},
            {"memory_gib": 0},
            {"max_running": 1},
            {"exec_timeout_s": 0},
            {"job_timeout_s": 0},
            {"inner_kill_after_s": 0},
        )
        for limits in cases:
            with self.subTest(limits=limits):
                self.configure({"limits": limits})
                with self.assertRaises(contract.CabinError) as caught:
                    state.load_limits()
                self.assertEqual(caught.exception.code, contract.Exit.PREREQUISITE)
                self.assertEqual(caught.exception.next, contract.ASK_OWNER)

    def test_damaged_configuration(self) -> None:
        """A damaged configuration stops; it is not replaced by a guess."""
        self.configure({"limits": {"cpus": 1}})
        self.configure({"limits": {"cpus": 2}})
        contract.paths().config.write_bytes(b"{")
        for _ in range(2):
            with self.assertRaises(state.Damaged):
                state.load_limits()


class KeepAwakeTest(StateTest):
    """The owner can turn off keeping the host awake (D-14)."""

    def configure(self, content: Any) -> None:
        """Write the owner configuration."""
        state.write_record(
            contract.paths().config, {"format": contract.FORMAT, **content}
        )

    def ask(self) -> tuple[bool, str]:
        """Return the answer and the warnings."""
        warnings: list[str] = []
        return state.keep_awake(warnings), " ".join(warnings)

    def test_default(self) -> None:
        """On without a configuration and without the key."""
        self.assertEqual(self.ask(), (True, ""))
        self.configure({"limits": {"cpus": 1}})
        self.assertEqual(self.ask(), (True, ""))

    def test_set(self) -> None:
        """Both values are obeyed, and the limits still load beside them."""
        for value in (False, True):
            self.configure({"keep_awake": value, "limits": {"cpus": 1}})
            self.assertEqual(self.ask(), (value, ""))
            self.assertEqual(state.load_limits().cpus, 1)

    def test_wrong_value(self) -> None:
        """Refused by load_limits; it does not turn anything off."""
        values: tuple[object, ...] = (0, "false", None, [])
        for value in values:
            with self.subTest(value=value):
                self.configure({"keep_awake": value})
                with self.assertRaises(contract.CabinError) as caught:
                    state.load_limits()
                self.assertEqual(caught.exception.code, contract.Exit.PREREQUISITE)
                self.assertIn("keep_awake", caught.exception.message)
                on, warnings = self.ask()
                self.assertTrue(on)
                self.assertIn("kept awake", warnings)

    def test_damaged(self) -> None:
        """A damaged file leaves it on, also if it said false, and says so."""
        self.configure({"keep_awake": False})
        contract.paths().config.write_bytes(b'{"keep_awake": false')
        for _ in range(2):
            on, warnings = self.ask()
            self.assertTrue(on)
            self.assertIn("kept awake", warnings)

    def test_unreadable_or_newer(self) -> None:
        """What cannot be read is never taken for false, and nothing is raised."""
        path = contract.paths().config
        self.configure({"keep_awake": False})
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        on, warnings = self.ask()
        self.assertTrue(on)
        self.assertIn("kept awake", warnings)
        path.chmod(0o600)
        path.write_bytes(NEWER)
        on, warnings = self.ask()
        self.assertTrue(on)
        self.assertIn("kept awake", warnings)


class ProjectTest(StateTest):
    """Project records."""

    def load(self, project: str) -> contract.ProjectRecord | None:
        """Load a project into ``self.warnings``."""
        return state.load_project(project, self.warnings)

    def test_save_load_delete(self) -> None:
        """Deleting forgets the record and keeps the backups."""
        self.assertIsNone(self.load("p"))
        seed: contract.SeedInfo = {"repo": "r", "ref": "main", "commit": "0" * 40}
        state.save_project(project_record("p", seed=seed))
        self.assertEqual(self.load("p"), project_record("p", seed=seed))
        backup = contract.paths().backup("p", "b1")
        backup.parent.mkdir(mode=0o700)
        backup.write_bytes(b"tar")
        state.delete_project("p")
        self.assertIsNone(self.load("p"))
        self.assertEqual(backup.read_bytes(), b"tar")
        self.assertEqual(state.list_projects(), [])

    def test_list(self) -> None:
        """Names are sorted; a folder without a record is not a project."""
        self.assertEqual(state.list_projects(), [])
        for name in ("zz", "aa", "mm"):
            state.save_project(project_record(name))
        contract.paths().project("no-record").mkdir()
        (contract.paths().projects / "Bad.Name").mkdir()
        self.assertEqual(state.list_projects(), ["aa", "mm", "zz"])

    def test_damaged_record_is_rebuilt(self) -> None:
        """T-53: the record comes from the previous copy and is reported."""
        state.save_project(project_record("p"))
        state.save_project(project_record("p", sandbox_id="id-2"))
        contract.paths().project_record("p").write_bytes(b"{")
        self.assertEqual(self.load("p"), project_record("p"))
        self.assertTrue(self.warnings)

    def test_damaged_record_and_copy(self) -> None:
        """T-71: the project stays recorded and is not reported as unknown."""
        state.save_project(project_record("p"))
        state.save_project(project_record("p"))
        path = contract.paths().project_record("p")
        path.write_bytes(b"{")
        path.with_name("project.json.prev").write_bytes(b"{")
        for _ in range(2):
            with self.assertRaises(state.Damaged):
                self.load("p")
        self.assertEqual(state.list_projects(), ["p"])
        state.save_project(project_record("p"))
        self.assertEqual(self.load("p"), project_record("p"))

    def test_record_that_does_not_fit(self) -> None:
        """A record with missing or wrong fields counts as damaged."""
        missing = dict(project_record("p"))
        del missing["sandbox_id"]
        for bad in (
            missing,
            project_record("p", project="q"),
            project_record("p", sandbox="other"),
            project_record("p", cpus="2"),
            project_record("p", cpus=True),
            project_record("p", seed={"repo": "r"}),
        ):
            with self.subTest(bad=bad):
                state.delete_project("p")
                state.save_project(project_record("p"))
                state.save_project(project_record("p"))
                path = contract.paths().project_record("p")
                path.write_text(json.dumps(bad), "utf-8")
                warnings: list[str] = []
                self.assertEqual(state.load_project("p", warnings), project_record("p"))
                self.assertTrue(warnings)

    def test_save_refuses_a_bad_record(self) -> None:
        """A record that could not be loaded is not written."""
        with self.assertRaises(ValueError):
            state.save_project(project_record("p", cpus="2"))
        with self.assertRaises(ValueError):
            state.save_project(project_record("p", project="../x"))
        self.assertEqual(state.list_projects(), [])


class AuditTest(StateTest):
    """The append-only audit log."""

    def add(self, command: str, project: str | None = "p") -> None:
        """Append one line."""
        state.audit(command, project, 0, contract.Changed.YES)

    def commands(self, project: str | None = None) -> list[str]:
        """Return the commands of the entries."""
        return [e["command"] for e in state.read_audit(project, self.warnings)]

    def test_entries(self) -> None:
        """Entries are complete, oldest first and can be filtered."""
        self.assertEqual(self.commands(), [])
        state.audit("create", "p", 0, contract.Changed.YES, {"a": "line\nbreak"})
        self.add("setup", None)
        state.audit("exec", "q", 6, contract.Changed.UNKNOWN)
        first, second, third = state.read_audit(None, self.warnings)
        self.assertEqual(
            (first["command"], first["project"], first["detail"], first["format"]),
            ("create", "p", {"a": "line\nbreak"}, contract.FORMAT),
        )
        self.assertRegex(first["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((second["project"], second["detail"]), (None, {}))
        self.assertEqual((third["exit_code"], third["changed"]), (6, "unknown"))
        self.assertEqual(self.commands("q"), ["exec"])
        self.assertEqual(self.warnings, [])
        mode = contract.paths().audit_log.stat().st_mode
        self.assertEqual(stat.S_IMODE(mode), 0o600)

    def test_append_only(self) -> None:
        """Earlier bytes never change."""
        self.add("create")
        log = contract.paths().audit_log
        before = log.read_bytes()
        inode = log.stat().st_ino
        self.add("rm")
        self.assertTrue(log.read_bytes().startswith(before))
        self.assertEqual(log.stat().st_ino, inode)

    def test_cut_off_last_line(self) -> None:
        """It is reported and skipped, and the next entry stays whole."""
        self.add("create")
        log = contract.paths().audit_log
        with open(log, "ab") as handle:
            handle.write(b'{"format": 1, "ts": "20')
        self.assertEqual(self.commands(), ["create"])
        self.assertEqual(len(self.warnings), 1)
        self.add("rm")
        self.warnings.clear()
        self.assertEqual(self.commands(), ["create", "rm"])
        self.assertEqual(len(self.warnings), 1)

    def test_damaged_lines(self) -> None:
        """A line that is not an entry is reported and skipped."""
        self.add("create")
        with open(contract.paths().audit_log, "ab") as handle:
            handle.write(b'\xff\n[]\n{"format": 1}\n')
        self.add("rm")
        self.assertEqual(self.commands(), ["create", "rm"])
        self.assertEqual(len(self.warnings), 3)

    def test_newer_entries(self) -> None:
        """A log of a newer cabin1 is neither read nor extended."""
        self.add("create")
        log = contract.paths().audit_log
        with open(log, "ab") as handle:
            handle.write(NEWER)
        before = log.read_bytes()
        for action in (self.commands, lambda: self.add("rm")):
            with self.assertRaises(contract.CabinError) as caught:
                action()
            self.assertEqual(caught.exception.code, contract.Exit.PREREQUISITE)
        self.assertEqual(log.read_bytes(), before)

    def test_processes_append_together(self) -> None:
        """Lines of processes that write at once stay whole."""
        argv = [sys.executable, "-c", APPENDER, str(kit.REPO / "lib"), str(self.root)]
        with ThreadPoolExecutor(4) as pool:
            done = list(pool.map(lambda name: capture(*argv, name), "abcd"))
        self.assertEqual([d.returncode for d in done], [0, 0, 0, 0])
        self.assertEqual(len(self.commands()), 160)
        self.assertEqual(self.warnings, [])


if __name__ == "__main__":
    unittest.main()
