"""Tests of ``cabin1 restore`` (unit D4, owner only).

The host is that of ``test_remove``, which also is the cabin1 process under
test. The backups are those of unit D3.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from kit import env, processes
from test_remove import (
    ARGV,
    FILES,
    NAME,
    PROJECT,
    HostCase,
    backups,
    calls,
    damage,
    files,
    held_in,
    ident,
    inside,
    lines,
    made_backups,
    make_project,
    open_records,
    project_file,
    put,
    record,
    run,
    saved,
)

from cabin1 import backup, contract, manifest, state

RESTORE = ("restore", "--project", PROJECT)
CHANGED = {"a.txt": "changed", "c.txt": "new"}
# The steps of ``create`` are reached while restore makes the new sandbox.
STEPS = (
    "check",
    "save-current",
    "remove-old",
    "record",
    "create",
    "record-id",
    "verify",
    "files",
    "finish",
)
CREATE_RECOVERY = ("recover", "recreate")


def removed_project(made: env.Env) -> str:
    """Create a project, back it up and remove it; return the backup ID."""
    make_project(made)
    item = str(run(made, *ARGV)["backup"])
    made.clear_trace()
    return item


def changed_project(made: env.Env) -> str:
    """Create a project that differs from its backup; return the backup ID."""
    make_project(made)
    item = saved(made)
    put(made, CHANGED)
    return item


class RestoreCase(HostCase):
    """``cabin1 restore`` on a fresh host."""

    def restored(self, data: dict[str, Any], item: str, content: Any = None) -> None:
        """The new sandbox holds the files of the backup and is stopped."""
        content = FILES if content is None else content
        self.assertEqual(data["backup"], item)
        self.assertEqual(data["sandbox_id"], ident(self.made))
        self.assertEqual(record(self.made)["sandbox_id"], ident(self.made))
        self.assertEqual(files(self.made), content)
        self.assertEqual(self.fake.sandboxes()[NAME]["status"], "stopped")
        self.assertEqual(open_records(self.made), [])


class RestoreTest(RestoreCase):
    """Restoring (design 10)."""

    def test_agent(self) -> None:
        """T-24: exit code 9 and nothing changed."""
        removed_project(self.made)
        data = self.cli(*RESTORE, code=9)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.assertNotIn(NAME, self.fake.sandboxes())
        self.assertFalse(project_file(self.made).exists())
        self.assertEqual(open_records(self.made), [])

    def test_after_rm(self) -> None:
        """T-14: the restored content is that of the backup."""
        item = removed_project(self.made)
        data = self.owner(*RESTORE)
        self.restored(data, item)
        self.assertEqual((data["saved"], data["changed"]), (None, "yes"))
        self.assertEqual(made_backups(self.made), [f"create {item} agent"])
        self.assertIn(item, lines(self.made, "presence.log")[-1])
        audit = (self.made.state / "audit.jsonl").read_text("utf-8").splitlines()
        self.assertEqual(json.loads(audit[-1])["command"], "restore")

    def test_a_damaged_record_named_by_id(self) -> None:
        """A record changed by hand gives a proper error and changes nothing."""
        item = removed_project(self.made)
        path = self.made.state / "projects" / PROJECT / "backups" / f"{item}.json"
        whole = json.loads(path.read_text("utf-8"))
        for field in ("size", "seed", "settings"):
            with self.subTest(missing=field):
                changed = {k: v for k, v in whole.items() if k != field}
                path.write_text(json.dumps(changed), "utf-8")
                data = self.owner(*RESTORE, "--backup", item, code=4)
                self.assertEqual(data["changed"], "no")
                self.assertIn(item, " ".join(data["warnings"]))
                self.assertNotIn(NAME, self.fake.sandboxes())
                self.assertFalse(project_file(self.made).exists())

    def test_seed_of_the_backup(self) -> None:
        """The record says again where the files came from."""
        make_project(self.made)
        seed = contract.SeedInfo(repo="r", ref="main", commit="0" * 40)
        with inside(self.made):
            found = state.load_project(PROJECT, [])
            if found is None:
                self.fail("the project has no record")
            found["seed"] = seed
            state.save_project(found)
            # ``seed`` saves the manifest before it records the seed.
            manifest.save(PROJECT, manifest.Manifest("r", "main", "0" * 40, ()))
        self.cli(*ARGV)
        self.owner(*RESTORE)
        self.assertEqual(record(self.made)["seed"], seed)

    def test_removed_outside_cabin1(self) -> None:
        """T-54: reported with the newest backup, and the owner restores it."""
        make_project(self.made)
        item = saved(self.made)
        other = self.fake.add_sandbox("cabin1-other")
        self.fake.remove_sandbox(NAME)
        report = self.cli("status", "--project", PROJECT)
        self.assertIn(item, json.dumps(report))
        self.restored(self.owner(*RESTORE), item)
        self.assertEqual(self.fake.sandboxes()["cabin1-other"]["id"], other)

    def test_over_a_changed_project(self) -> None:
        """The current files are backed up before the sandbox is replaced."""
        item = changed_project(self.made)
        before = ident(self.made)
        data = self.owner(*RESTORE)
        self.restored(data, item)
        self.assertNotEqual(data["sandbox_id"], before)
        newest = backups(self.made)[-1]
        self.assertEqual(data["saved"], newest["id"])
        self.assertIn(f"check {newest['id']}", lines(self.made, "backup.log"))
        self.assertEqual(made_backups(self.made), [f"create {newest['id']} automatic"])

    def test_over_an_unchanged_project(self) -> None:
        """Nothing to save: no new backup."""
        make_project(self.made)
        item = saved(self.made)
        data = self.owner(*RESTORE)
        self.restored(data, item)
        self.assertIsNone(data["saved"])
        self.assertEqual(made_backups(self.made), [])

    def test_a_named_backup(self) -> None:
        """``--backup`` chooses an older one."""
        make_project(self.made)
        item = saved(self.made, {"old.txt": "old"})
        newest = saved(self.made)
        data = self.owner(*RESTORE, "--backup", item)
        self.restored(data, item, {"old.txt": "old"})
        # The newest backup holds the current files already: none is made.
        self.assertEqual(data["saved"], newest)
        self.assertEqual(made_backups(self.made), [])

    def test_damaged_newest_backup(self) -> None:
        """T-55: refused, naming the previous good backup."""
        sandbox_id = make_project(self.made)
        good = saved(self.made, {"old.txt": "old"})
        bad = saved(self.made)
        damage(self.made, bad)
        put(self.made, CHANGED)
        data = self.owner(*RESTORE, code=8)
        self.assertIn(good, data["message"])
        self.assertEqual(data["changed"], "no")
        self.kept(sandbox_id)
        self.assertEqual(open_records(self.made), [])
        self.restored(self.owner(*RESTORE, "--backup", good), good, {"old.txt": "old"})

    def test_current_files_cannot_be_saved(self) -> None:
        """Nothing is removed."""
        changed_project(self.made)
        sandbox_id = ident(self.made)
        (self.made.root / "backup-fails").touch()
        self.owner(*RESTORE, code=6)
        self.kept(sandbox_id)
        self.assertEqual(files(self.made), CHANGED)

    def test_blocked_sandbox(self) -> None:
        """It cannot be backed up, so it is not replaced."""
        changed_project(self.made)
        sandbox_id = ident(self.made)
        self.fake.set_sandbox(NAME, mcp_servers=["sample"])
        data = self.owner(*RESTORE, code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.kept(sandbox_id)
        self.assertEqual(made_backups(self.made), [])

    def test_another_id(self) -> None:
        """A sandbox that replaced the recorded one is left."""
        make_project(self.made)
        saved(self.made)
        self.fake.remove_sandbox(NAME)
        other = self.fake.add_sandbox(NAME)
        self.owner(*RESTORE, code=5)
        self.kept(other)

    def test_sandbox_without_any_record(self) -> None:
        """A sandbox that cabin1 did not record is not replaced."""
        removed_project(self.made)
        other = self.fake.add_sandbox(NAME)
        self.owner(*RESTORE, code=5)
        self.assertEqual(self.fake.sandboxes()[NAME]["id"], other)
        self.assertEqual(len(calls(self.made, "rm")), 1)

    def test_unrecorded_sandbox(self) -> None:
        """T-63: the owner removes it first."""
        item = removed_project(self.made)
        self.made.owner_present = True
        self.killed("record-id", *RESTORE)
        sandbox_id = ident(self.made)
        data = self.owner(*RESTORE, code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(ident(self.made), sandbox_id)
        self.owner("rm", "--without-backup", "--project", PROJECT)
        self.restored(self.owner(*RESTORE), item)

    def five(self, origin: str) -> str:
        """Fill the retention of one origin; return the oldest backup."""
        make_project(self.made)
        oldest = saved(self.made, {"old.txt": "old"}, origin)
        for number in range(backup.KEEP - 1):
            saved(self.made, {"n.txt": str(number)}, origin)
        return oldest

    def ids(self) -> list[str]:
        """Return the IDs of the backups."""
        return [found["id"] for found in backups(self.made)]

    def test_retention_keeps_the_source(self) -> None:
        """The safety backup does not prune the backup that is restored."""
        oldest = self.five("automatic")
        put(self.made, CHANGED)
        data = self.owner(*RESTORE, "--backup", oldest)
        self.restored(data, oldest, {"old.txt": "old"})
        self.assertEqual(len(self.ids()), backup.KEEP + 1)  # beside the newest ones
        self.assertIn(oldest, self.ids())

    def test_retention_keeps_the_backup_of_an_unfinished_restore(self) -> None:
        """Backups made before the repeat do not prune its source."""
        oldest = self.five("agent")
        self.made.owner_present = True
        self.killed("remove-old", *RESTORE, "--backup", oldest)
        saved(self.made)
        saved(self.made)
        self.assertIn(oldest, self.ids())
        self.restored(self.owner(*RESTORE), oldest, {"old.txt": "old"})

    def test_backup_pruned_while_the_owner_confirmed(self) -> None:
        """Nothing is removed if it is gone when the project is held."""
        item = changed_project(self.made)
        sandbox_id = ident(self.made)
        (self.made.root / "pruned-before-lock").write_text(item, "utf-8")
        data = self.owner(*RESTORE, code=4)
        self.assertEqual(data["changed"], "no")
        self.kept(sandbox_id)
        self.assertEqual(open_records(self.made), [])

    def test_nothing_to_restore(self) -> None:
        """Exit code 4 for an unknown project or backup."""
        self.owner(*RESTORE, code=4)
        make_project(self.made)
        self.owner(*RESTORE, code=4)
        saved(self.made)
        data = self.owner(*RESTORE, "--backup", "b-none", code=4)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(calls(self.made, "rm"), [])


class FailedRestoreTest(RestoreCase):
    """A restore that fails before it removes anything (design 11)."""

    def test_a_failed_restore_is_not_unfinished(self) -> None:
        """Nothing was removed, so a later restore takes the newest backup."""
        make_project(self.made)
        old = saved(self.made, {"old.txt": "old"})
        put(self.made, CHANGED)
        (self.made.root / "backup-fails").touch()
        self.owner(*RESTORE, "--backup", old, code=6)
        (self.made.root / "backup-fails").unlink()
        self.assertEqual(open_records(self.made), [])
        newest = saved(self.made, {"new.txt": "new"})
        self.restored(self.owner(*RESTORE), newest, {"new.txt": "new"})


class RestoreRecoveryTest(RestoreCase):
    """An interrupted restore (design 11, T-43)."""

    def interrupted(self, step: str) -> str:
        """Kill a restore over a changed project; return the backup ID."""
        item = changed_project(self.made)
        self.made.owner_present = True
        self.killed(step, *RESTORE)
        return item

    def test_not_finished_by_recovery(self) -> None:
        """Another command leaves it, and ``status`` shows it."""
        self.interrupted("remove-old")
        sandbox_id = ident(self.made)
        self.cli("repair", "--project", PROJECT)
        self.assertEqual(ident(self.made), sandbox_id)
        self.assertEqual(calls(self.made, "rm"), [])
        report = self.cli("status", "--project", PROJECT)
        self.assertIn('"restore"', json.dumps(report))

    def test_repeat_uses_the_same_backup(self) -> None:
        """Also when the safety backup is newer now."""
        item = self.interrupted("remove-old")
        self.assertNotEqual(backups(self.made)[-1]["id"], item)
        self.cli("repair", "--project", PROJECT)
        data = self.owner(*RESTORE)
        self.restored(data, item)
        self.assertIn(item, " ".join(data["warnings"]))
        self.assertEqual(len(backups(self.made)), 2)

    def test_work_after_an_interrupted_restore_is_saved(self) -> None:
        """Files made in the new sandbox are backed up before the repeat."""
        item = self.interrupted("files")
        put(self.made, {"later.txt": "work"})
        data = self.owner(*RESTORE)
        self.restored(data, item)
        self.assertEqual(held_in(self.made, data["saved"]), {"later.txt": "work"})

    def test_a_failed_repeat_keeps_the_unfinished_restore(self) -> None:
        """The record of the interrupted one still names its backup."""
        item = self.interrupted("files")
        put(self.made, {"later.txt": "work"})
        (self.made.root / "backup-fails").touch()
        self.owner(*RESTORE, code=6)
        noted = [found["data"].get("backup") for found in open_records(self.made)]
        self.assertEqual(noted, [item])

    def every_step(self, prepare: Any) -> None:
        """Stop at every step, repeat, compare."""

        def make() -> env.Env:
            made = self.make_env(owner=True)
            prepare(made)
            made.clear_trace()
            return made

        processes.check_interruption(
            make,
            RESTORE,
            STEPS,
            recovery_steps=CREATE_RECOVERY,
            unrepeatable=("record-id",),  # T-63
        )

    def test_every_step_after_rm(self) -> None:
        """A removed project."""
        self.every_step(removed_project)

    def test_every_step_over_a_changed_project(self) -> None:
        """A project that still has its sandbox."""
        self.every_step(changed_project)

    def test_older_backups_stay(self) -> None:
        """A restore removes no backup."""
        make_project(self.made)
        first = saved(self.made, {"x": "1"})
        saved(self.made)
        self.owner(*RESTORE)
        self.assertIn(first, [b["id"] for b in backups(self.made)])


if __name__ == "__main__":
    unittest.main()
