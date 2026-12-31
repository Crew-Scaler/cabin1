"""Tests of ``cabin1 rm`` and ``rm --without-backup`` (unit D4).

cabin1 runs as a real process with the backups of unit D3. The replaced sbx runs
nothing inside a sandbox, so, as ``test_backup`` does, the scripts of ``backup``
run here in a folder that stands for the project of each sandbox. Run with a
cabin1 command line, this file is that process. ``test_restore`` and
``test_update`` use the same host.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess  # nosec B404  # runs ``find`` as the sandbox would
import sys
import tarfile
import unittest
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import IO, Any, cast
from unittest import mock

from kit import env, jsoncheck, processes
from test_backup import OTHER, local_run, settle_times

from cabin1 import (
    backup,
    contract,
    locks,
    manifest,
    presence,
    recovery,
    remove,
    sbx,
    state,
)

PROGRAM = Path(__file__).resolve()
PROJECT = "t-1"
NAME = "cabin1-t-1"
ARGV = ("rm", "--project", PROJECT)
UNSAFE = ("rm", "--without-backup", "--project", PROJECT)
STEPS = ("check", "backup", "remove", "forget")
RECOVERY_STEPS = ("recover", "finish")
UNSAFE_STEPS = ("check", "remove", "forget")
FILES = {"a.txt": "one", "sub/b.txt": "two"}
# Not a command of cabin1: the test file makes a backup, as another command would.
SEED = "--seed"


# --- Inside the sandboxes -----------------------------------------------------


def _root() -> Path:
    """Return the folder of the test host, which holds the state folder."""
    return contract.state_root().parent


def _log(name: str, line: str) -> None:
    with open(_root() / name, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _folder(sandbox_id: str) -> Path:
    """Return the folder that stands for the project in one sandbox."""
    folder = _root() / "boxes" / sandbox_id / "project"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def set_box(sandbox_id: str, content: dict[str, str]) -> None:
    """Set the files of one sandbox."""
    folder = _folder(sandbox_id)
    shutil.rmtree(folder)
    folder.mkdir()
    for name, text in content.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, "utf-8")
    settle_times(folder)


def box(sandbox_id: str) -> dict[str, str]:
    """Return the files of one sandbox."""
    folder = _folder(sandbox_id)
    return {
        path.relative_to(folder).as_posix(): path.read_text("utf-8")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def _run_inside_sandboxes() -> None:
    """Let the scripts of ``backup``, and ``find``, run on the files of a sandbox.

    The replaced sbx gets each call first: it logs it and starts the sandbox.
    With the file ``backup-fails``, a sandbox sends no archive.
    """
    real_run, real_probe = sbx.Sbx.run, sbx.Sbx.probe

    def folder_of(client: sbx.Sbx, name: str) -> Path:
        return _folder(next(e.id for e in client.ls() if e.name == name))

    def run_script(
        client: sbx.Sbx, name: str, argv: Sequence[str], **options: Any
    ) -> sbx.Completed:
        if not any("cabin1/skipped.json" in part for part in argv):
            return real_run(client, name, argv, **options)
        real_run(client, name, argv, timeout_s=options["timeout_s"])
        if "pack" in argv and (_root() / "backup-fails").exists():
            options["stdout"].write(b"not an archive")
            return sbx.Completed(0)
        folder = folder_of(client, name)
        settle_times(folder)  # two runs give the same archive
        return local_run(folder, name, argv, **options)

    def probe(client: sbx.Sbx, name: str, argv: Sequence[str]) -> sbx.Completed | None:
        done = real_probe(client, name, argv)
        if done is None or argv[0] != "find":
            return done
        found = subprocess.run(  # nosec B603  # the arguments of cabin1
            list(argv),
            cwd=folder_of(client, name),
            capture_output=True,
            timeout=60,
            check=False,
        )
        return sbx.Completed(found.returncode, found.stdout)

    setattr(sbx.Sbx, "run", run_script)
    setattr(sbx.Sbx, "probe", probe)


def _watch() -> None:
    """Log the backups made and checked, and what the owner is asked.

    With the file ``pruned-before-lock``, the backup that it names is removed
    before the project is held, as a backup made meanwhile could prune it.
    """
    create, check = backup.create, backup.check
    require, prepare = presence.require, recovery.prepare

    def made(ctx: contract.Context, project: str, origin: str) -> contract.BackupRecord:
        found = create(ctx, project, origin)
        _log("backup.log", f"create {found['id']} {origin}")
        return found

    def checked(project: str, found: contract.BackupRecord) -> None:
        _log("backup.log", f"check {found['id']}")
        check(project, found)

    def asked(action: str) -> None:
        _log("presence.log", action)
        require(action)

    def prepared(ctx: contract.Context, project: str, wait_s: float) -> list[str]:
        gone = _root() / "pruned-before-lock"
        if gone.exists():
            item = gone.read_text("utf-8")
            contract.paths().backup(project, item).unlink()
        return prepare(ctx, project, wait_s)

    setattr(backup, "create", made)
    setattr(backup, "check", checked)
    setattr(presence, "require", asked)
    setattr(recovery, "prepare", prepared)


def prepare_host() -> None:
    """Make this process the cabin1 under test."""
    _run_inside_sandboxes()
    _watch()


def _seed(origin: str) -> int:
    """Back up the project, holding it, and print the ID."""
    ctx = contract.Context(OTHER, {"project": PROJECT, "wait": 30}, [])
    holder = contract.Active(id="seed", command="backup", deadline=None)
    # Not ``operations.using``: it would settle what a test has interrupted.
    with locks.project_lock(PROJECT, contract.Lock.EXCLUSIVE, 30, holder):
        item = backup.create(ctx, PROJECT, origin)["id"]
    recovery.stop_sandbox(ctx, NAME)
    print(item)
    return 0


def host_cli(argv: list[str]) -> int:
    """Run one cabin1 command, or make a backup."""
    if argv[0] == SEED:
        _run_inside_sandboxes()
        return _seed(argv[1])
    prepare_host()
    return contract.main(argv)


# --- The test host ------------------------------------------------------------


@contextlib.contextmanager
def inside(made: env.Env) -> Iterator[None]:
    """Let the product's functions of this process use the state of a host."""
    with mock.patch.object(contract, "state_root", lambda: made.state):
        yield


def run(made: env.Env, *argv: str, code: int = 0, **options: Any) -> dict[str, Any]:
    """Run a command, check its JSON and exit code, and return the object."""
    result = made.run(*argv, **options)
    made.settle()
    data = jsoncheck.check(result.stdout, result.code)
    if result.code != code:
        raise AssertionError(f"expected exit code {code}: {data}\n{result.stderr}")
    return data


def ident(made: env.Env) -> str:
    """Return the ID of the project's sandbox."""
    return str(made.fake.sandboxes()[NAME]["id"])


def files(made: env.Env) -> dict[str, str]:
    """Return the files of the project's sandbox."""
    with inside(made):
        return box(ident(made))


def put(made: env.Env, content: dict[str, str]) -> None:
    """Set the files of the project's sandbox."""
    with inside(made):
        set_box(ident(made), content)


def make_project(made: env.Env, content: dict[str, str] | None = None) -> str:
    """Create the project with files; return the ID of its sandbox."""
    run(made, "create", "--project", PROJECT)
    put(made, FILES if content is None else content)
    return ident(made)


def saved(
    made: env.Env, content: dict[str, str] | None = None, origin: str = "agent"
) -> str:
    """Back up the files, or other content in their place; return the ID."""
    present = files(made)
    put(made, present if content is None else content)
    result = made.run(SEED, origin)
    made.settle()
    if result.code != 0:
        raise AssertionError(f"no backup: {result.stderr}")
    made.clock.advance(2)  # what is made later is newer
    put(made, present)
    return result.stdout.strip()


def backups(made: env.Env) -> list[contract.BackupRecord]:
    """Return the backups of the project, oldest first."""
    with inside(made):
        folder = contract.paths().project(PROJECT) / "backups"
    found = [
        cast(contract.BackupRecord, json.loads(path.read_text("utf-8")))
        for path in folder.glob("*.json")
        if path.with_suffix(".tar").is_file()
    ]
    return sorted(found, key=lambda r: (r["created_at"], r["id"]))


def held_in(made: env.Env, item: str) -> dict[str, str]:
    """Return the files that a backup holds."""
    with inside(made):
        path = contract.paths().backup(PROJECT, item)
    found = {}
    with tarfile.open(path) as archive:
        for member in archive:
            head, _, name = member.name.partition("/")
            if head == "files" and member.isreg():
                content = cast(IO[bytes], archive.extractfile(member))
                found[name] = content.read().decode("utf-8")
    return found


def damage(made: env.Env, item: str) -> None:
    """Change a backup file so that its checksum fails."""
    with inside(made):
        path = contract.paths().backup(PROJECT, item)
    path.write_bytes(path.read_bytes() + b"x")


def project_file(made: env.Env) -> Path:
    """Where the project record is."""
    return made.state / "projects" / PROJECT / "project.json"


def record(made: env.Env) -> dict[str, Any]:
    """Read the project record."""
    found: dict[str, Any] = json.loads(project_file(made).read_text("utf-8"))
    return found


def open_records(made: env.Env) -> list[dict[str, Any]]:
    """Return the unfinished operation records."""
    folder = made.state / "projects" / PROJECT / "operations"
    return [json.loads(p.read_text("utf-8")) for p in sorted(folder.glob("*.json"))]


def calls(made: env.Env, command: str) -> list[list[str]]:
    """Return the sbx calls of one command."""
    return [c["argv"] for c in made.fake.calls() if c["argv"][0] == command]


def lines(made: env.Env, name: str) -> list[str]:
    """Return the lines of a log of the stand-ins."""
    path = made.root / name
    return path.read_text("utf-8").splitlines() if path.exists() else []


def made_backups(made: env.Env) -> list[str]:
    """Return the backups that cabin1 made."""
    return [n for n in lines(made, "backup.log") if n.startswith("create")]


class HostCase(unittest.TestCase):
    """Fresh hosts that run a test file as cabin1."""

    program = PROGRAM

    def setUp(self) -> None:
        self.made = self.make_env()
        self.fake = self.made.fake

    def make_env(self, owner: bool = False) -> env.Env:
        """Return a fresh host that is removed after the test."""
        made = env.Env(program=self.program)
        made.owner_present = owner
        self.addCleanup(made.close)
        return made

    def cli(self, *argv: str, code: int = 0, **options: Any) -> dict[str, Any]:
        """Run a command as an agent."""
        self.made.owner_present = False
        return run(self.made, *argv, code=code, **options)

    def owner(self, *argv: str, code: int = 0, **options: Any) -> dict[str, Any]:
        """Run a command with the owner present."""
        self.made.owner_present = True
        return run(self.made, *argv, code=code, **options)

    def gone(self) -> None:
        """The sandbox and the project record are removed."""
        self.assertNotIn(NAME, self.fake.sandboxes())
        self.assertFalse(project_file(self.made).exists())

    def killed(self, step: str, *argv: str) -> None:
        """Run a command until ``kill -9`` at the step."""
        self.made.clear_trace()
        self.made.run(*argv, stop_at=step)
        self.made.settle()
        self.assertTrue(self.made.killed.exists(), f"{step} was not reached")
        self.assertEqual(self.made.killed.read_text("utf-8"), step)

    def kept(self, sandbox_id: str) -> None:
        """The sandbox is still there and nothing removed it."""
        self.assertEqual(self.fake.sandboxes()[NAME]["id"], sandbox_id)
        self.assertEqual(calls(self.made, "rm"), [])


# --- rm -----------------------------------------------------------------------


class RemoveTest(HostCase):
    """``cabin1 rm`` (design 9, 10 and 11)."""

    def test_backs_up_and_removes(self) -> None:
        """T-14: the backup is complete before the sandbox is removed."""
        make_project(self.made)
        data = self.cli(*ARGV)
        (found,) = backups(self.made)
        self.assertEqual((data["backup"], found["origin"]), (found["id"], "agent"))
        self.assertEqual(held_in(self.made, found["id"]), FILES)
        self.assertEqual((data["removed"], data["changed"]), (True, "yes"))
        self.assertIn(f"check {found['id']}", lines(self.made, "backup.log"))
        self.assertEqual(
            calls(self.made, "rm"), [["rm", NAME, "--force", "--no-input"]]
        )
        self.gone()
        self.assertEqual(open_records(self.made), [])
        audit = (self.made.state / "audit.jsonl").read_text("utf-8").splitlines()
        last = json.loads(audit[-1])
        self.assertEqual((last["command"], last["project"]), ("rm", PROJECT))
        self.cli(*ARGV, code=4)

    def test_unchanged_project(self) -> None:
        """T-51: no new backup, so it works with a full disk."""
        make_project(self.made)
        item = saved(self.made)
        config = {"format": 1, "limits": {"min_free_disk_gib": 10**9}}
        (self.made.state / "config.json").write_text(json.dumps(config), "utf-8")
        self.assertEqual(self.cli(*ARGV)["backup"], item)
        self.assertEqual(made_backups(self.made), [])
        self.assertIn(f"check {item}", lines(self.made, "backup.log"))
        self.gone()

    def test_changed_project(self) -> None:
        """A changed file gives a new backup."""
        make_project(self.made)
        old = saved(self.made, {"a.txt": "older"})
        data = self.cli(*ARGV)
        self.assertNotEqual(data["backup"], old)
        self.assertEqual(held_in(self.made, data["backup"]), FILES)

    def test_damaged_latest_backup(self) -> None:
        """A backup that fails its checksum is not relied on."""
        make_project(self.made)
        old = saved(self.made)
        damage(self.made, old)
        data = self.cli(*ARGV)
        self.assertNotEqual(data["backup"], old)
        self.assertIn(old, " ".join(data["warnings"]))
        self.gone()

    def test_backup_fails(self) -> None:
        """Nothing is removed and nothing stays open."""
        sandbox_id = make_project(self.made)
        (self.made.root / "backup-fails").touch()
        self.cli(*ARGV, code=6)
        self.kept(sandbox_id)
        self.assertTrue(project_file(self.made).exists())
        self.assertEqual(open_records(self.made), [])

    def test_each_tracked_path_is_looked_at_once(self) -> None:
        """A long list of skipped folders does not multiply the work of ``rm``."""
        looked: list[str] = []

        class Item:  # pylint: disable=too-few-public-methods
            """A tracked path that counts how often it is read."""

            def __init__(self, path: str) -> None:
                self._path = path

            @property
            def path(self) -> str:
                """Return the path."""
                looked.append(self._path)
                return self._path

        items = tuple(Item(f"d{number}/node_modules/x") for number in range(200))
        found = manifest.Manifest("repo", "main", "1" * 40, cast(Any, items))
        skipped = [f"d{number}/node_modules/" for number in range(100, 300)]
        saved_backup = cast(contract.BackupRecord, {"skipped": skipped})
        ctx = contract.Context(remove.COMMANDS[0], {"project": PROJECT})
        load = mock.patch("cabin1.manifest.load", return_value=found)
        with inside(self.made), load:
            # pylint: disable-next=protected-access
            remove._warn_tracked(ctx, PROJECT, saved_backup)
        self.assertLessEqual(len(looked), 2 * len(items))
        (warning,) = ctx.warnings
        self.assertIn("(d100/node_modules, d101/node_modules,", warning)

    def test_tracked_files_in_skipped_folders(self) -> None:
        """Design 10: ``rm`` warns about them."""
        content = {"a.txt": "one", "node_modules/x.js": "x", "node_modules/y.js": "y"}
        make_project(self.made, content)
        written = {
            "format": 1,
            "repo": "r",
            "ref": "main",
            "commit": "0" * 40,
            "items": [["node_modules/x.js", "100644", "1" * 40, "excluded"]],
        }
        path = self.made.state / "projects" / PROJECT / "seed-manifest.json"
        path.write_text(json.dumps(written), "utf-8")
        data = self.cli(*ARGV)
        warned = [w for w in data["warnings"] if "tracked" in w]
        self.assertEqual(len(warned), 1, data)
        self.assertIn("node_modules", warned[0])
        self.assertFalse(path.exists())
        kept = held_in(self.made, data["backup"])
        self.assertEqual(kept, {"a.txt": "one", "node_modules/x.js": "x"})

    def test_unknown_project(self) -> None:
        """Exit code 4."""
        data = self.cli(*ARGV, code=4)
        self.assertEqual(data["changed"], "no")
        self.assertFalse((self.made.state / "projects").exists())

    def test_another_id(self) -> None:
        """Exit code 5 for a sandbox that is not the recorded one."""
        make_project(self.made)
        self.fake.remove_sandbox(NAME)
        other = self.fake.add_sandbox(NAME)
        data = self.cli(*ARGV, code=5)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.kept(other)
        self.assertEqual(made_backups(self.made), [])

    def test_removed_outside_cabin1(self) -> None:
        """The owner restores it; the record stays."""
        make_project(self.made)
        self.fake.remove_sandbox(NAME)
        data = self.cli(*ARGV, code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertTrue(project_file(self.made).exists())

    def test_blocked_sandbox(self) -> None:
        """It is not started for a backup, and it is kept."""
        sandbox_id = make_project(self.made)
        self.fake.set_sandbox(NAME, mcp_servers=["sample"])
        before = calls(self.made, "exec")
        data = self.cli(*ARGV, code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.kept(sandbox_id)
        self.assertEqual(made_backups(self.made), [])
        self.assertEqual(calls(self.made, "exec"), before)

    def test_never_created(self) -> None:
        """A record without a sandbox is just forgotten."""
        self.killed("create", "create", "--project", PROJECT)
        self.assertIsNone(record(self.made)["sandbox_id"])
        data = self.cli(*ARGV)
        self.assertIsNone(data["backup"])
        self.gone()

    def test_lost_job(self) -> None:
        """A job whose worker is gone is written as lost first."""
        sandbox_id = make_project(self.made)
        job = contract.JobRecord(
            format=contract.FORMAT,
            id="j1",
            project=PROJECT,
            sandbox_id=sandbox_id,
            kind="run",
            state="running",
            argv=["true"],
            task=None,
            data={},
            created_at=contract.timestamp(),
            ended_at=None,
            timeout_s=60,
            started_awake=None,
            deadline_at=None,
            worker_pid=None,
            exit_code=None,
            truncated=False,
            message=None,
        )
        with inside(self.made):
            state.write_record(contract.paths().job(PROJECT, "j1"), job)
        self.cli(*ARGV)
        path = self.made.state / "projects" / PROJECT / "jobs" / "j1.json"
        self.assertEqual(json.loads(path.read_text("utf-8"))["state"], "lost")
        self.gone()

    def test_busy_project(self) -> None:
        """Exit code 5 while other work holds the project."""
        sandbox_id = make_project(self.made)
        holder = contract.Active(id="other", command="run", deadline=None)
        with inside(self.made):
            with locks.project_lock(PROJECT, contract.Lock.SHARED, 0, holder):
                data = self.cli(*ARGV, "--wait", "0", code=5)
        self.assertEqual(data["active"]["id"], "other")
        self.kept(sandbox_id)


class RemoveRecoveryTest(HostCase):
    """An interrupted ``rm`` (design 11, T-43 and T-64)."""

    def test_every_step(self) -> None:
        """Stop at every step, also of the recovery, and repeat."""

        def make() -> env.Env:
            made = self.make_env()
            make_project(made)
            return made

        processes.check_interruption(make, ARGV, STEPS, recovery_steps=RECOVERY_STEPS)

    def interrupted(self, step: str) -> str:
        """Kill ``rm`` at the step; return the ID of the sandbox."""
        sandbox_id = make_project(self.made)
        self.killed(step, *ARGV)
        return sandbox_id

    def settled(self) -> str:
        """Let ``repair`` settle it, and return its warnings and repairs."""
        result = self.made.run("repair", "--project", PROJECT)
        data = jsoncheck.check(result.stdout, result.code)
        return " ".join(data["warnings"] + data.get("repaired", []))

    def test_finished_by_another_command(self) -> None:
        """The removal is finished once the backup passes again."""
        self.interrupted("remove")
        self.made.clear_trace()
        said = self.settled()
        self.assertIn("finish", self.made.steps_reached())
        self.assertIn(backups(self.made)[0]["id"], said)
        self.gone()
        self.assertEqual(open_records(self.made), [])

    def test_damaged_backup(self) -> None:
        """T-64: nothing is removed."""
        sandbox_id = self.interrupted("remove")
        item = open_records(self.made)[0]["data"]["backup"]
        damage(self.made, item)
        self.assertIn("removed nothing", self.settled())
        self.kept(sandbox_id)
        self.assertTrue(project_file(self.made).exists())
        self.assertEqual(open_records(self.made), [])

    def test_another_id(self) -> None:
        """A sandbox that replaced the recorded one is left."""
        self.interrupted("remove")
        self.fake.remove_sandbox(NAME)
        other = self.fake.add_sandbox(NAME)
        self.settled()
        self.kept(other)
        self.assertTrue(project_file(self.made).exists())

    def test_no_backup_yet(self) -> None:
        """Interrupted before the backup: nothing is removed."""
        sandbox_id = self.interrupted("backup")
        self.assertIn("removed nothing", self.settled())
        self.kept(sandbox_id)

    def test_removed_outside_before_the_removal(self) -> None:
        """A sandbox that someone else removed keeps its record."""
        self.interrupted("backup")
        item = saved(self.made)
        path = next((self.made.state / "projects" / PROJECT / "operations").glob("*n"))
        found = json.loads(path.read_text("utf-8"))
        found["data"]["backup"] = item
        path.write_text(json.dumps(found), "utf-8")
        self.fake.remove_sandbox(NAME)
        self.settled()
        self.assertTrue(project_file(self.made).exists())

    def test_false_owner_record(self) -> None:
        """T-64: a record of ``rm --without-backup`` removes nothing."""
        sandbox_id = make_project(self.made)
        saved(self.made)
        false = {
            "format": 1,
            "id": "o1",
            "command": "rm --without-backup",
            "project": PROJECT,
            "sandbox": NAME,
            "sandbox_id": sandbox_id,
            "step": "remove",
            "started_at": contract.timestamp(),
            "data": {},
        }
        with inside(self.made):
            state.write_record(contract.paths().operation(PROJECT, "o1"), false)
        self.assertIn("owner", self.settled())
        self.kept(sandbox_id)


# --- rm --without-backup ------------------------------------------------------


class WithoutBackupTest(HostCase):
    """``cabin1 rm --without-backup`` (design 10 and 11)."""

    def test_agent(self) -> None:
        """T-24: exit code 9 and nothing changed."""
        sandbox_id = make_project(self.made)
        data = self.cli(*UNSAFE, code=9)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.kept(sandbox_id)
        self.assertTrue(project_file(self.made).exists())

    def test_age_of_the_backup(self) -> None:
        """The owner sees how old the newest backup is before confirming."""
        make_project(self.made)
        item = saved(self.made)
        self.made.clock.advance(3 * 3600 + 60)
        data = self.owner(*UNSAFE)
        (asked,) = lines(self.made, "presence.log")
        self.assertIn("3 hours", asked)
        self.assertGreaterEqual(data["backup_age_s"], 3 * 3600)
        self.assertEqual((data["backup"], data["removed"]), (item, True))
        self.assertEqual(made_backups(self.made), [])
        self.gone()
        self.assertEqual([b["id"] for b in backups(self.made)], [item])

    def test_no_backup(self) -> None:
        """The owner is told that there is none."""
        make_project(self.made)
        data = self.owner(*UNSAFE)
        self.assertIn("no backup", lines(self.made, "presence.log")[0])
        self.assertIsNone(data["backup"])
        self.gone()

    def test_blocked_sandbox(self) -> None:
        """A sandbox that cannot be backed up can be removed."""
        make_project(self.made)
        self.fake.set_sandbox(NAME, mcp_servers=["sample"])
        self.owner(*UNSAFE)
        self.gone()

    def test_unrecorded_sandbox(self) -> None:
        """Design 11: the owner sees its details and confirms."""
        self.killed("record-id", "create", "--project", PROJECT)
        sandbox_id = ident(self.made)
        self.cli(*ARGV, code=8)
        self.kept(sandbox_id)
        self.cli(*UNSAFE, code=9)
        self.kept(sandbox_id)
        data = self.owner(*UNSAFE)
        self.assertIn(sandbox_id, lines(self.made, "presence.log")[-1])
        self.assertEqual(data["sandbox_details"]["id"], sandbox_id)
        self.gone()
        self.cli("create", "--project", PROJECT)

    def test_sandbox_without_any_record(self) -> None:
        """cabin1 touches only what it recorded (design 9)."""
        other = self.fake.add_sandbox(NAME)
        data = self.owner(*UNSAFE, code=5)
        self.assertEqual(data["changed"], "no")
        self.kept(other)

    def test_unknown_project(self) -> None:
        """Exit code 4."""
        self.owner(*UNSAFE, code=4)

    def test_removed_outside_cabin1(self) -> None:
        """The record is forgotten; the backups stay."""
        make_project(self.made)
        saved(self.made)
        self.fake.remove_sandbox(NAME)
        data = self.owner(*UNSAFE)
        self.assertFalse(data["removed"])
        self.gone()
        self.assertEqual(len(backups(self.made)), 1)

    def test_another_id(self) -> None:
        """A sandbox that replaced the recorded one is left."""
        make_project(self.made)
        self.fake.remove_sandbox(NAME)
        other = self.fake.add_sandbox(NAME)
        self.owner(*UNSAFE, code=5)
        self.kept(other)
        self.assertEqual(open_records(self.made), [])

    def test_cut_off_after_the_project_was_forgotten(self) -> None:
        """The owner's repeat leaves no unfinished record."""
        make_project(self.made)
        self.made.owner_present = True
        self.killed("forget", *UNSAFE)
        project_file(self.made).unlink()
        self.owner(*UNSAFE)
        self.assertEqual(open_records(self.made), [])

    def test_every_step(self) -> None:
        """The owner repeats an interrupted removal."""

        def make() -> env.Env:
            made = self.make_env(owner=True)
            make_project(made)
            return made

        processes.check_interruption(make, UNSAFE, UNSAFE_STEPS)

    def test_never_finished_by_recovery(self) -> None:
        """Another command leaves it to the owner."""
        sandbox_id = make_project(self.made)
        self.made.owner_present = True
        self.killed("remove", *UNSAFE)
        self.cli("repair", "--project", PROJECT)
        self.kept(sandbox_id)
        (left,) = open_records(self.made)
        self.assertEqual(left["command"], "rm --without-backup")
        self.owner(*UNSAFE)
        self.gone()
        self.assertEqual(open_records(self.made), [])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in (
        "create",
        "rm",
        "repair",
        "restore",
        "status",
        SEED,
    ):
        sys.exit(host_cli(sys.argv[1:]))
    unittest.main()
