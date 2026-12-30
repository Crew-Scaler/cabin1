"""Tests of stop, repair, idle stop and damaged records (C9, design 6 and 11).

The commands run in this process with the replaced sbx.
"""

# One file on purpose: unit C9 owns this test module only.
# pylint: disable=too-many-lines
# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import io
import json
import os
import threading
import unittest
from collections.abc import Iterator
from typing import Any
from unittest import mock

from kit import common, env, jsoncheck
from test_execute import recent_backup

from cabin1 import (
    contract,
    defaults,
    execute,
    jobrecords,
    locks,
    operations,
    recovery,
    state,
)

PROJECT = "t-1"
NAME = "cabin1-t-1"
OTHER = "t-2"
OTHER_NAME = "cabin1-t-2"
INSTALL = "cabin1-t-1.install-ab12"
SHARED = contract.Command(
    name="exec",
    handler=contract.Stub("C7"),
    lock=contract.Lock.SHARED,
    steps=("exec",),
    options=(),
    example=(),
    uses_sandbox=True,
)
JOB = contract.Command(
    name="run",
    handler=contract.Stub("C8"),
    lock=contract.Lock.JOB,
    steps=("record",),
    options=(),
    example=(),
    uses_sandbox=True,
)


def holder(command: str) -> contract.Active:
    """Return who holds a lock, as others see it."""
    return {"id": contract.new_id(), "command": command, "deadline": None}


class RecoveryCase(unittest.TestCase):
    """One state folder, replaced sbx and project records."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)
        self.fake = self.made.fake
        path = f"{self.fake.program.parent}:{env.SYSTEM_PATH}"
        for patch in (
            mock.patch.dict(os.environ, {"PATH": path}),
            mock.patch.object(contract, "state_root", lambda: self.made.state),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.configure()

    def configure(self) -> None:
        """Write an owner configuration with short limits."""
        config = {"format": contract.FORMAT, "limits": common.SHORT_LIMITS}
        contract.paths().config.write_text(json.dumps(config), "utf-8")

    # --- What is there --------------------------------------------------------

    def project(
        self,
        project: str = PROJECT,
        status: str = "running",
        deny: bool = True,
        **fields: Any,
    ) -> str:
        """Add a project with its sandbox and record; return the sandbox ID."""
        name = contract.sandbox_name(project)
        ident = self.fake.add_sandbox(name, status)
        if deny:
            self.fake.add_rule(name, "**", "deny")
        self.record(project, ident, **fields)
        return ident

    def record(self, project: str, ident: str | None, **fields: Any) -> None:
        """Write a project record."""
        record: dict[str, Any] = {
            "format": contract.FORMAT,
            "project": project,
            "sandbox": contract.sandbox_name(project),
            "sandbox_id": ident,
            "created_at": contract.timestamp(),
            "image_digest": contract.image_pin().digest,
            "cpus": 2,
            "memory_gib": 4,
            "disk_gib": 20,
            "stuck": None,
            "seed": None,
            "last_install": None,
            "last_submit": None,
            **fields,
        }
        state.save_project(record)  # type: ignore[arg-type]

    def loaded(self, project: str = PROJECT) -> contract.ProjectRecord:
        """Return the record of a project."""
        record = state.load_project(project, [])
        if record is None:
            self.fail(f"there is no record of {project}")
        return record

    def damage(self, project: str = PROJECT) -> None:
        """Break the project record and its previous copy."""
        path = contract.paths().project_record(project)
        path.write_text("{broken", "utf-8")
        path.with_name(path.name + ".prev").write_text("{broken", "utf-8")

    def backup(self, ident: str, project: str = PROJECT, **fields: Any) -> None:
        """Write a backup record."""
        item = contract.new_id()
        record = {
            "format": contract.FORMAT,
            "id": item,
            "project": project,
            "sandbox_id": ident,
            "created_at": contract.timestamp(),
            "origin": "agent",
            "size": 1,
            "sha256": "0" * 64,
            "skipped": [],
            "settings": {"cpus": 2, "memory_gib": 4, "disk_gib": 20},
            "seed": None,
            **fields,
        }
        state.write_record(contract.paths().backup_record(project, item), record)

    def job(self, job_state: str = "running", project: str = PROJECT) -> str:
        """Write a job record with output; no worker holds its lock."""
        item = contract.new_id()
        record = {
            "format": contract.FORMAT,
            "id": item,
            "project": project,
            "sandbox_id": None,
            "kind": "run",
            "state": job_state,
            "argv": ["true"],
            "task": None,
            "data": {},
            "created_at": contract.timestamp(),
            "ended_at": None,
            "timeout_s": 60,
            "started_awake": None,
            "deadline_at": None,
            "worker_pid": None,
            "exit_code": None,
            "truncated": False,
            "message": None,
        }
        state.write_record(contract.paths().job(project, item), record)
        output = contract.paths().job_output(project, item, "stdout")
        output.write_text("half", "utf-8")
        return item

    def job_record(self, item: str, project: str = PROJECT) -> dict[str, Any]:
        """Return a job record as it is on disk."""
        record = state.read_record(contract.paths().job(project, item), [])
        if record is None:
            self.fail(f"there is no record of job {item}")
        return record

    @contextlib.contextmanager
    def live_job(self, item: str) -> Iterator[None]:
        """Hold what the worker of a job holds."""
        lock = contract.paths().job(PROJECT, item).with_suffix(".lock")
        with locks.project_lock(PROJECT, contract.Lock.JOB, 0, holder("run")):
            with locks.file_lock(lock) as held:
                self.assertTrue(held)
                yield

    def pend(self) -> None:
        """Record a stop that is pending, as after a timeout."""
        execute.record_pending_stop(PROJECT, "A command reached its time limit.")

    def pending(self) -> bool:
        """Tell whether a stop is pending."""
        return execute.pending_stop(PROJECT) is not None

    # --- What is called -------------------------------------------------------

    def context(self, command: contract.Command = SHARED) -> contract.Context:
        """Return the context of a command that uses the sandbox."""
        return contract.Context(command, {"project": PROJECT})

    def prepare(
        self, command: contract.Command = SHARED, project: str = PROJECT
    ) -> list[str]:
        """Prepare as a command would."""
        return recovery.prepare(self.context(command), project, 1.0)

    def cabin1(self, *argv: str) -> tuple[int, dict[str, Any]]:
        """Run ``stop`` or ``repair`` in this process."""
        out = io.StringIO()
        registry = contract.Registry.of(recovery.COMMANDS)
        with contextlib.redirect_stderr(io.StringIO()):
            code = contract.main(argv, registry=registry, out=out)
        return code, json.loads(out.getvalue())

    def calls(self, *words: str) -> list[list[str]]:
        """Return the sbx calls that start with these words."""
        return [
            call["argv"]
            for call in self.fake.calls()
            if call["argv"][: len(words)] == list(words)
        ]

    def status(self, name: str = NAME) -> str:
        """Return the status of a sandbox."""
        return str(self.fake.sandboxes()[name]["status"])

    def changes(self, name: str = NAME) -> list[list[str]]:
        """Return the sbx calls that changed one sandbox."""
        changing = (
            ["stop"],
            ["rm"],
            ["exec"],
            ["policy", "deny"],
            ["policy", "allow"],
            ["policy", "rm"],
        )
        return [
            call["argv"]
            for call in self.fake.calls()
            if name in call["argv"]
            and any(call["argv"][: len(w)] == w for w in changing)
            and "printenv" not in call["argv"]  # the read-only check of defaults
        ]


class StopSandboxTest(RecoveryCase):
    """``stop_sandbox``."""

    def test_stops_a_running_sandbox(self) -> None:
        """The sandbox is stopped and the change is noted."""
        self.project()
        ctx = self.context()
        self.assertTrue(recovery.stop_sandbox(ctx, NAME))
        self.assertEqual(self.status(), "stopped")
        self.assertEqual(ctx.changed, contract.Changed.YES)

    def test_stopped_and_missing_sandboxes(self) -> None:
        """Both count as stopped and nothing changes."""
        self.project(status="stopped")
        ctx = self.context()
        self.assertTrue(recovery.stop_sandbox(ctx, NAME))
        self.assertTrue(recovery.stop_sandbox(ctx, OTHER_NAME))
        self.assertEqual(ctx.changed, contract.Changed.NO)

    def test_stuck_sandbox_is_recorded_and_cleared(self) -> None:
        """A stop that does not finish marks the record until one does."""
        self.project()
        self.fake.on("stop", hang=True, times=1)
        self.assertFalse(recovery.stop_sandbox(self.context(), NAME))
        self.assertIsNotNone(self.loaded()["stuck"])
        self.assertTrue(recovery.stop_sandbox(self.context(), NAME))
        self.assertIsNone(self.loaded()["stuck"])

    def test_damaged_configuration(self) -> None:
        """The shipped limits are used, with a warning."""
        self.project()
        contract.paths().config.write_text("{broken", "utf-8")
        ctx = self.context()
        self.assertTrue(recovery.stop_sandbox(ctx, NAME))
        self.assertEqual(self.status(), "stopped")
        self.assertTrue(ctx.warnings)

    def test_damaged_project_record(self) -> None:
        """The sandbox is stopped anyway."""
        self.project()
        self.damage()
        ctx = self.context()
        self.assertTrue(recovery.stop_sandbox(ctx, NAME))
        self.assertEqual(self.status(), "stopped")
        self.assertTrue(ctx.warnings)


class StopCommandTest(RecoveryCase):
    """``cabin1 stop``."""

    def test_stop_and_repeat(self) -> None:
        """Success, also if already stopped; pending stops are cleared."""
        self.project()
        self.pend()
        code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual((code, data["changed"]), (0, "yes"), data)
        self.assertEqual((data["sandbox"], data["cancelled"]), (NAME, []))
        self.assertEqual(self.status(), "stopped")
        self.assertFalse(self.pending())
        self.assertEqual(state.read_audit(PROJECT, [])[-1]["command"], "stop")
        code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual((code, data["changed"]), (0, "no"), data)

    def test_unknown_project(self) -> None:
        """A sandbox that cabin1 did not record is not touched."""
        self.fake.add_sandbox("cabin1-t-none")
        code, data = self.cabin1("stop", "--project", "t-none")
        self.assertEqual(code, contract.Exit.NOT_FOUND, data)
        self.assertEqual(self.changes("cabin1-t-none"), [])

    def test_it_never_waits(self) -> None:
        """A busy project is stopped all the same."""
        self.project()
        with locks.project_lock(PROJECT, contract.Lock.EXCLUSIVE, 0, holder("x")):
            code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual(code, 0, data)
        self.assertEqual(self.status(), "stopped")

    def test_cancels_the_job_first(self) -> None:
        """The worker is asked to end the job before the sandbox is stopped."""
        self.project()
        item = self.job()
        seen: list[str] = []

        def cancel(project: str, _warnings: list[str]) -> list[str]:
            seen.append(f"{project} {self.status()}")
            return [item]

        with self.live_job(item), mock.patch.object(jobrecords, "cancel", cancel):
            code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual((code, data["cancelled"]), (0, [item]), data)
        self.assertEqual(seen, [f"{PROJECT} running"])
        self.assertEqual(self.status(), "stopped")

    def test_damaged_configuration_still_cancels(self) -> None:
        """``stop`` works and the job is asked to end."""
        self.project()
        item = self.job()
        contract.paths().config.write_text("{broken", "utf-8")
        with self.live_job(item):
            code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual((code, data["cancelled"]), (0, [item]), data)
        self.assertTrue(
            contract.paths().job(PROJECT, item).with_suffix(".cancel").exists()
        )
        self.assertEqual(self.status(), "stopped")
        self.assertTrue(data["warnings"])

    def test_damaged_project_record(self) -> None:
        """``stop`` works with a damaged record."""
        self.project()
        self.damage()
        code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual(code, 0, data)
        self.assertEqual(self.status(), "stopped")
        self.assertTrue(data["warnings"])

    def test_stop_that_never_returns(self) -> None:
        """T-86: blocked project, restart named, others unaffected."""
        self.project()
        self.project(OTHER)
        self.fake.on("stop", NAME, hang=True)
        code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
        self.assertIn("sbx daemon restart", data["message"])
        self.assertIsNotNone(self.loaded()["stuck"])
        self.assertTrue(self.pending())
        self.assertEqual(len(self.calls("stop", NAME)), 1)
        with self.assertRaises(contract.CabinError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        self.assertIn("sbx daemon restart", caught.exception.message)
        code, data = self.cabin1("stop", "--project", OTHER)
        self.assertEqual(code, 0, data)

    def test_after_the_restart(self) -> None:
        """The next command completes the stop and unblocks the project."""
        self.project(status="stopped", stuck=contract.timestamp())
        self.pend()
        self.assertTrue(self.prepare())
        self.assertIsNone(self.loaded()["stuck"])
        self.assertFalse(self.pending())


class LeftoverTest(RecoveryCase):
    """Leftover install sandboxes (design 8 and 9, T-66)."""

    def setUp(self) -> None:
        super().setUp()
        # Unit D5 is not built: an ``install`` whose recovery leaves the sandbox,
        # as one does when deleting it fails.
        command = contract.Command(
            name="install",
            handler=contract.Stub("D5"),
            lock=contract.Lock.EXCLUSIVE,
            steps=("one",),
            options=(),
            example=(),
            recover=lambda _ctx, _record: [],
        )
        self.install = command
        registry = contract.Registry.of([command])
        patch = mock.patch.object(contract, "discover", lambda: registry)
        patch.start()
        self.addCleanup(patch.stop)

    def leftover(self, name: str = INSTALL) -> None:
        """Add an install sandbox with its allow rule."""
        self.fake.add_sandbox(name)
        self.fake.add_rule(name, "pypi.org:443")

    def interrupted(self, name: str = INSTALL, project: str = PROJECT) -> None:
        """Leave an ``install`` that was interrupted after it recorded ``name``."""
        ctx = contract.Context(self.install, {"project": project})
        sandbox = contract.sandbox_name(project)
        with contextlib.suppress(KeyboardInterrupt):
            with operations.operation(ctx, project, sandbox, None) as record:
                record.note(install=name)
                raise KeyboardInterrupt

    def kept(self, name: str = INSTALL) -> bool:
        """Tell whether cabin1 still has the name apart from operation records."""
        return defaults.kept_file(name).is_file()

    def test_unrecorded_one_is_only_reported(self) -> None:
        """Design 9: a name in no record is neither removed nor started."""
        self.project()
        self.leftover()
        self.assertEqual(self.prepare(), [])
        for argv in (("repair",), ("repair", "--project", PROJECT)):
            code, data = self.cabin1(*argv)
            self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
            self.assertIn(INSTALL, " ".join(data["left_to_owner"]))
            self.assertEqual((data["repaired"], data["changed"]), ([], "no"))
        self.assertEqual(self.changes(INSTALL), [])
        self.assertEqual(self.status(INSTALL), "running")
        self.assertFalse(self.kept())

    def test_unrecorded_one_of_a_project_without_a_record(self) -> None:
        """``repair --project`` reports it too."""
        self.leftover()
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
        self.assertIn(INSTALL, " ".join(data["left_to_owner"]))
        self.assertEqual(self.changes(INSTALL), [])

    def test_a_stop_keeps_the_name_beyond_the_record(self) -> None:
        """The delete failed in a live ``install``, whose record then ends."""
        self.project()
        ctx = contract.Context(self.install, {"project": PROJECT})
        with operations.operation(ctx, PROJECT, NAME, None) as record:
            record.note(install=INSTALL)
            self.leftover()
            self.assertTrue(recovery.stop_sandbox(ctx, INSTALL))
        self.assertIn(INSTALL, " ".join(self.prepare()))
        self.assertNotIn(INSTALL, self.fake.sandboxes())

    def test_name_stays_while_a_record_has_it(self) -> None:
        """It is not dropped before the sandbox is even created."""
        self.project()
        ctx = contract.Context(self.install, {"project": PROJECT})
        with operations.operation(ctx, PROJECT, NAME, None) as record:
            record.note(install=INSTALL)
            recovery.stop_sandbox(ctx, NAME)
            code, data = self.cabin1("repair")
            self.assertEqual(code, 0, data)
            self.assertTrue(self.kept())
        self.prepare()
        self.assertFalse(self.kept())

    def test_stop_works_if_the_name_cannot_be_kept(self) -> None:
        """A full disk does not keep a sandbox running; it is said."""
        self.project()
        self.interrupted()
        ctx = self.context()
        with mock.patch.object(state, "write_record", side_effect=OSError("full")):
            self.assertTrue(recovery.stop_sandbox(ctx, NAME))
        self.assertEqual(self.status(), "stopped")
        self.assertIn("full", " ".join(ctx.warnings))

    def test_delete_works_if_the_name_cannot_be_kept(self) -> None:
        """A full disk does not stop a removal (design 10)."""
        self.project(status="stopped")
        self.leftover()
        self.interrupted()
        with mock.patch.object(state, "write_record", side_effect=OSError("full")):
            ctx = self.context()
            done = recovery._delete_leftover(  # pylint: disable=protected-access
                ctx, recovery.sbx.Sbx(state.load_limits()), INSTALL
            )
        self.assertIn("deleted", done)
        self.assertNotIn(INSTALL, self.fake.sandboxes())
        self.assertIn("full", " ".join(ctx.warnings))

    def test_prepare_deletes_it_without_starting_it(self) -> None:
        """It is deleted and reported; a second time there is nothing."""
        self.project()
        self.leftover()
        self.interrupted()
        ctx = self.context()
        done = recovery.prepare(ctx, PROJECT, 1.0)
        self.assertIn(INSTALL, " ".join(done))
        self.assertNotIn(INSTALL, self.fake.sandboxes())
        self.assertEqual(self.calls("exec", "--no-input", INSTALL), [])
        self.assertEqual(ctx.changed, contract.Changed.YES)
        self.assertFalse(self.kept())
        self.assertEqual(self.prepare(), [])

    def test_one_of_a_live_operation_stays(self) -> None:
        """T-58: an install that runs is not touched."""
        self.project()
        self.leftover()
        ctx = contract.Context(JOB, {"project": PROJECT})
        with operations.operation(ctx, PROJECT, NAME, None) as record:
            record.note(install=INSTALL)
            self.prepare()
            code, data = self.cabin1("repair")
        self.assertEqual(code, 0, data)
        self.assertEqual(self.changes(INSTALL), [])

    def test_delete_fails_for_a_while(self) -> None:
        """Stopped, blocked, reported; the project works; deleted later."""
        self.project()
        self.leftover()
        self.interrupted()
        self.fake.on("rm", exit=1, stderr="error: busy\n")
        done = self.prepare()
        self.assertIn(INSTALL, " ".join(done))
        # The settle ended the record, so the name is kept apart from it.
        self.assertEqual(operations.unfinished(PROJECT, []), [])
        self.assertTrue(self.kept())
        self.assertEqual(self.status(INSTALL), "stopped")
        rules = [r for r in self.fake.rules() if r.get("sandbox_id") == INSTALL]
        self.assertEqual(
            [(r["decision"], r["resources"]) for r in rules], [("deny", ["**"])]
        )
        self.assertEqual(self.calls("exec", "--no-input", INSTALL), [])
        self.fake.on("rm", exit=0, apply=True)
        self.prepare()
        self.assertNotIn(INSTALL, self.fake.sandboxes())
        self.assertFalse(self.kept())

    def test_delete_and_stop_fail_permanently(self) -> None:
        """Nothing raises; the rules are closed; ``repair`` succeeds."""
        self.project()
        self.leftover()
        self.interrupted()
        self.fake.on("rm", INSTALL, hang=True)
        self.fake.on("stop", INSTALL, hang=True)
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual(code, 0, data)
        self.assertIn(INSTALL, " ".join(data["repaired"]))
        self.assertIsNone(self.loaded()["stuck"])
        rules = [r for r in self.fake.rules() if r.get("sandbox_id") == INSTALL]
        self.assertEqual([r["decision"] for r in rules], ["deny"])
        tried = len(self.calls("rm", INSTALL))
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual(code, 0, data)
        self.assertGreater(len(self.calls("rm", INSTALL)), tried)

    def test_only_of_the_own_project_in_prepare(self) -> None:
        """``repair`` without a project handles all of them."""
        self.project()
        self.leftover("cabin1-t-2.install-cd34")
        self.interrupted("cabin1-t-2.install-cd34", OTHER)
        self.assertEqual(self.prepare(), [])
        code, data = self.cabin1("repair")
        self.assertEqual(code, 0, data)
        self.assertNotIn("cabin1-t-2.install-cd34", self.fake.sandboxes())


class ExposureTest(RecoveryCase):
    """Exposed sandboxes, missing deny rules and kit rules (design 6)."""

    def test_missing_deny_rule(self) -> None:
        """Stopped first, then the rule is put back."""
        self.project(deny=False)
        self.pend()
        done = self.prepare()
        self.assertTrue(done)
        self.assertEqual(
            [argv[:2] for argv in self.changes()],
            [["stop", NAME], ["policy", "deny"]],
        )
        self.assertFalse(self.pending())
        self.assertEqual(self.prepare(), [])

    def test_missing_deny_rule_of_a_stopped_sandbox(self) -> None:
        """The rule is added without starting it."""
        self.project(status="stopped", deny=False)
        self.prepare()
        self.assertEqual(self.status(), "stopped")
        self.assertEqual(len(self.calls("policy", "deny")), 1)

    def test_exposed_beside_a_job(self) -> None:
        """An exposed sandbox is stopped at once; it is not repaired."""
        self.project()
        self.fake.set_sandbox(NAME, ports=[{"host_port": 8000}])
        item = self.job()
        with self.live_job(item):
            done = self.prepare()
        self.assertIn(NAME, " ".join(done))
        self.assertEqual(self.status(), "stopped")

    def test_exposed_and_stuck(self) -> None:
        """Reported as exposed and stuck; the owner is asked."""
        self.project()
        self.fake.set_sandbox(NAME, ports=[{"host_port": 8000}])
        self.fake.on("stop", hang=True)
        with self.assertRaises(contract.CabinError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.next, contract.ASK_OWNER)
        self.assertIn("exposed", caught.exception.message)
        self.assertIn("sbx daemon restart", caught.exception.message)
        self.assertTrue(self.pending())

    def test_kit_allow_rule(self) -> None:
        """The deny rule of the sandbox blocks it; the check then passes."""
        self.project(deny=False)
        kit_rule = {
            "id": "kit",
            "scope": f"sandbox:{NAME}",
            "sandbox_id": NAME,
            "resource_type": "network",
            "decision": "allow",
            "resources": ["kit.example:443"],
            "provenance": {"created_via": "kit"},
        }
        listing = json.dumps({"rules": [kit_rule]})
        self.fake.on("policy", "ls", contains="kit", stdout=listing)
        found = defaults.sandbox_findings(self.context(), NAME)
        self.assertIn("kit-allow-rules", [f.check for f in found])
        self.prepare()
        self.assertEqual([argv[5] for argv in self.calls("policy", "deny")], ["**"])
        found = defaults.sandbox_findings(self.context(), NAME)
        self.assertNotIn("kit-allow-rules", [f.check for f in found])

    def test_another_sandbox_of_the_same_name(self) -> None:
        """One with another ID is neither stopped nor repaired (T-63)."""
        self.record(PROJECT, "not-the-one")
        self.fake.add_sandbox(NAME)
        self.prepare()
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
        self.assertEqual(self.changes(), [])


class PendingStopTest(RecoveryCase):
    """A sandbox that still runs after a timeout."""

    def setUp(self) -> None:
        super().setUp()
        self.project()
        self.pend()

    def test_prepare_carries_it_out(self) -> None:
        """Nothing runs, so it is stopped."""
        done = self.prepare()
        self.assertIn(NAME, " ".join(done))
        self.assertEqual(self.status(), "stopped")
        self.assertFalse(self.pending())

    def test_exec_beside_a_job_goes_on(self) -> None:
        """The stop waits until the job ends."""
        with self.live_job(self.job()):
            self.assertEqual(self.prepare(), [])
        self.assertTrue(self.pending())
        self.assertEqual(self.status(), "running")

    def test_no_new_job_beside_a_running_one(self) -> None:
        """A second job is refused and the stop stays pending."""
        with self.live_job(self.job()):
            with self.assertRaises(contract.CabinError) as caught:
                self.prepare(JOB)
        self.assertEqual(caught.exception.code, contract.Exit.CONFLICT)
        self.assertTrue(self.pending())

    def test_no_new_job_before_the_stop(self) -> None:
        """A second job that waits out the first one stops the sandbox."""
        item = self.job()
        running, release = threading.Event(), threading.Event()
        real = locks.project_lock

        def work() -> None:
            with self.live_job(item):
                running.set()
                release.wait(20)

        first = threading.Thread(target=work)
        first.start()
        self.addCleanup(first.join)
        self.addCleanup(release.set)
        self.assertTrue(running.wait(20))

        def noticed(
            project: str, mode: contract.Lock, wait_s: float, who: contract.Active
        ) -> contextlib.AbstractContextManager[None]:
            if mode is contract.Lock.JOB:
                release.set()  # the first job ends while the second one waits
            return real(project, mode, wait_s, who)

        with mock.patch.object(locks, "project_lock", noticed):
            done = self.prepare(JOB)
        self.assertIn(NAME, " ".join(done))
        self.assertEqual(self.status(), "stopped")
        self.assertFalse(self.pending())

    def test_repair_never_waits_for_it(self) -> None:
        """While work runs, ``repair`` leaves it and says so."""
        with locks.project_lock(PROJECT, contract.Lock.SHARED, 0, holder("exec")):
            code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual(code, 0, data)
        self.assertTrue(self.pending())
        self.assertIn("pending", " ".join(data["warnings"]))
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual((code, data["changed"]), (0, "yes"), data)
        self.assertFalse(self.pending())


class IdleTest(RecoveryCase):
    """Idle stop (D-7): 2 hours with no session or job."""

    OLD = "2020-01-01T00:00:00Z"

    def setUp(self) -> None:
        super().setUp()
        self.project()

    def age(self) -> None:
        """Make the last use of the sandbox old."""
        self.fake.set_sandbox(NAME, created_at=self.OLD)

    def test_idle_sandbox_is_stopped(self) -> None:
        """Also by ``repair``."""
        self.age()
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual(code, 0, data)
        self.assertIn(NAME, " ".join(data["repaired"]))
        self.assertEqual(self.status(), "stopped")

    def test_recently_used(self) -> None:
        """It is left alone."""
        self.assertEqual(self.prepare(), [])
        self.assertEqual(self.status(), "running")

    def test_with_work(self) -> None:
        """A holder of the project keeps it running."""
        self.age()
        with locks.project_lock(PROJECT, contract.Lock.SHARED, 0, holder("exec")):
            self.assertEqual(self.prepare(), [])
        self.assertEqual(self.status(), "running")

    def test_with_a_session(self) -> None:
        """An open session keeps it running."""
        self.age()
        self.fake.set_sandbox(NAME, sessions=1)
        self.assertEqual(self.prepare(), [])
        self.assertEqual(self.status(), "running")


class LostJobTest(RecoveryCase):
    """Jobs whose worker is gone (T-44, T-58, T-70)."""

    def test_it_is_written_and_the_sandbox_stopped(self) -> None:
        """The output stays readable."""
        self.project()
        item = self.job()
        done = self.prepare()
        self.assertIn(item, " ".join(done))
        record = self.job_record(item)
        self.assertEqual(record["state"], "lost")
        self.assertIsNotNone(record["ended_at"])
        self.assertEqual(self.status(), "stopped")
        output = contract.paths().job_output(PROJECT, item, "stdout")
        self.assertEqual(output.read_text("utf-8"), "half")

    def test_cut_output_stays_marked(self) -> None:
        """What the worker marked as cut is in the record of the lost job."""
        self.project()
        item = self.job()
        mark = contract.paths().job(PROJECT, item).with_suffix(".cut")
        mark.touch()
        self.prepare()
        record = self.job_record(item)
        self.assertEqual((record["state"], record["truncated"]), ("lost", True))
        self.assertFalse(mark.exists())

    def test_a_live_job_is_not_touched(self) -> None:
        """T-58: ``repair`` and ``exec`` leave a running job alone."""
        self.project()
        item = self.job()
        with self.live_job(item):
            self.assertEqual(self.prepare(), [])
            code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual((code, data["repaired"]), (0, []), data)
        self.assertEqual(self.job_record(item)["state"], "running")
        self.assertEqual(self.changes(), [])

    def test_several_commands_at_once(self) -> None:
        """T-70: the project is recovered and no command stays stuck."""
        self.project()
        item = self.job()
        argv = ("repair", "--project", PROJECT)
        started = [self.made.start(*argv) for _ in range(3)]
        results = [running.finish() for running in started]
        for result in results:
            self.assertEqual(result.code, 0, result.stdout)
        repaired = [r.data["repaired"] for r in results]
        self.assertEqual(sum(item in " ".join(done) for done in repaired), 1)
        self.assertEqual(self.job_record(item)["state"], "lost")


class RebuildTest(RecoveryCase):
    """Damaged project records (T-53, T-71)."""

    def setUp(self) -> None:
        super().setUp()
        self.ident = self.project()

    def test_from_a_backup(self) -> None:
        """A backup holds the ID; the record is rebuilt and reported."""
        seed = {"repo": "r", "ref": "main", "commit": "c"}
        self.backup(self.ident, seed=seed)
        self.damage()
        ctx = self.context()
        recovery.prepare(ctx, PROJECT, 1.0)
        record = self.loaded()
        self.assertEqual((record["sandbox_id"], record["seed"]), (self.ident, seed))
        self.assertIn("rebuilt", " ".join(ctx.warnings))

    def test_from_an_operation_record(self) -> None:
        """An unfinished operation holds the ID."""
        ctx = contract.Context(JOB, {"project": PROJECT})
        with operations.operation(ctx, PROJECT, NAME, self.ident):
            self.damage()
            found = recovery.rebuild_project(self.context(), PROJECT)
        if found is None:
            self.fail("the record was not rebuilt")
        self.assertEqual(found["sandbox_id"], self.ident)

    def test_nothing_proves_the_sandbox(self) -> None:
        """T-71: an unknown sandbox is reported, not taken over."""
        self.backup("another-id")
        self.damage()
        self.assertIsNone(recovery.rebuild_project(self.context(), PROJECT))
        with self.assertRaises(state.Damaged):
            self.prepare()
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual((code, data["next"]), (3, "ask_owner"), data)
        self.assertEqual(self.changes(), [])
        with self.assertRaises(state.Damaged):
            state.load_project(PROJECT, [])

    def test_the_sandbox_fails_the_checks(self) -> None:
        """A published port: not taken over."""
        self.backup(self.ident)
        self.damage()
        self.fake.set_sandbox(NAME, ports=[{"host_port": 8000}])
        self.assertIsNone(recovery.rebuild_project(self.context(), PROJECT))
        with self.assertRaises(state.Damaged):
            state.load_project(PROJECT, [])
        self.assertEqual(self.changes(), [])

    def test_the_registry_is_not_guessed(self) -> None:
        """T-53: ``repair`` leaves the repository registry to the owner."""
        contract.paths().repos.write_text("{broken", "utf-8")
        code, data = self.cabin1("repair")
        self.assertEqual(code, 0, data)
        self.assertEqual(contract.paths().repos.read_text("utf-8"), "{broken")


class CommandRebuildTest(RecoveryCase):
    """Commands that use the sandbox rebuild a damaged record first (design 11)."""

    def check_command(self, *argv: str) -> None:
        """Damage a record that a backup proves and run the real command."""
        ident = self.project()
        self.backup(ident)
        self.damage()
        staging = contract.paths().staging(PROJECT)
        staging.mkdir(mode=0o700)
        (staging / "in.txt").write_text("in\n", "utf-8")
        result = self.made.run(*argv)
        self.made.settle()
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 0, f"{data}\n{result.stderr}")
        self.assertIn("rebuilt", " ".join(data["warnings"]))
        self.assertEqual(self.loaded()["sandbox_id"], ident)

    def test_create(self) -> None:
        """``create`` returns the rebuilt project."""
        self.check_command("create", "--project", PROJECT)

    def test_exec(self) -> None:
        """``exec`` runs in the rebuilt project."""
        self.check_command("exec", "--project", PROJECT, "--", "true")

    def test_cp(self) -> None:
        """``cp`` looks for the project before it recovers."""
        self.check_command(
            "cp", "--project", PROJECT, "--in", "in.txt", "--to", "in.txt"
        )

    def test_run(self) -> None:
        """``run`` leaves the recovery to the worker."""
        self.check_command("run", "--project", PROJECT, "--", "true")


class ReplacedSandboxTest(RecoveryCase):
    """A sandbox of that name with another ID is never stopped (section 9)."""

    def setUp(self) -> None:
        super().setUp()
        self.project()
        self.fake.remove_sandbox(NAME)
        self.fake.add_sandbox(NAME, status="running")
        self.fake.add_rule(NAME, "**", "deny")

    def untouched(self) -> None:
        """It still runs and was not asked to stop."""
        self.assertEqual(self.calls("stop"), [])
        self.assertEqual(self.status(), "running")

    def test_stop_sandbox(self) -> None:
        """The recorded sandbox counts as gone."""
        ctx = self.context()
        self.assertTrue(recovery.stop_sandbox(ctx, NAME))
        self.assertIn("not the one", " ".join(ctx.warnings))
        self.untouched()

    def test_stop_command(self) -> None:
        """Exit code 8: the owner decides."""
        code, data = self.cabin1("stop", "--project", PROJECT)
        self.assertEqual((code, data.get("next")), (8, "ask_owner"), data)
        self.untouched()

    def test_a_pending_stop(self) -> None:
        """It was for the recorded sandbox, which is gone."""
        self.pend()
        execute.settle_pending_stop(self.context(), PROJECT, 0)
        self.untouched()

    def test_create(self) -> None:
        """Refused with exit code 5 before anything is done to it."""
        result = self.made.run("create", "--project", PROJECT)
        self.assertEqual(result.code, 5, result.stdout)
        self.untouched()


class UnansweringTest(RecoveryCase):
    """A sandbox that does not answer, with real commands and workers."""

    def project(self, *args: Any, **kwargs: Any) -> str:
        """With a recent backup: these tests count stops, not recovery points."""
        ident = super().project(*args, **kwargs)
        recent_backup(self.made)
        return ident

    def configure(self) -> None:
        """Probes are given up on after a moment."""
        limits = {**common.SHORT_LIMITS, "probe_timeout_s": 1}
        config = {"format": contract.FORMAT, "limits": limits}
        contract.paths().config.write_text(json.dumps(config), "utf-8")

    def process(self, *argv: str) -> dict[str, Any]:
        """Run cabin1 as a process and expect success."""
        result = self.made.run(*argv)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 0, f"{data}\n{result.stderr}")
        return data

    def test_the_job_beside_it_is_lost(self) -> None:
        """One stop; the sandbox is started again and the command runs."""
        self.project()
        self.fake.on("exec", contains="make", hang=True)
        job = self.process("run", "--project", PROJECT, "--", "make")["job"]["id"]
        self.fake.on("exec", contains="true", hang=True, times=1)
        self.process("exec", "--project", PROJECT, "--", "ls")
        self.made.settle()
        record = self.job_record(job)
        self.assertEqual(record["state"], "lost", record)
        self.assertIn("did not answer", record["message"])
        self.assertEqual(len(self.calls("stop")), 1)
        self.assertEqual(self.status(), "running")
        jobs = contract.paths().project(PROJECT) / "jobs"
        self.assertEqual(list(jobs.glob("*.lost")), [])

    def test_before_a_new_job(self) -> None:
        """``run`` looks too."""
        self.project()
        self.fake.on("exec", contains="true", hang=True, times=1)
        data = self.process("run", "--project", PROJECT, "--", "make")
        self.made.settle()
        self.assertEqual(len(self.calls("stop")), 1)
        self.assertIn("did not answer", " ".join(data["warnings"]))


class StoppedSandboxTest(RecoveryCase):
    """A stopped sandbox hides its ports, so it is checked again once it runs."""

    def project(self, *args: Any, **kwargs: Any) -> str:
        """With a recent backup: these tests count stops, not recovery points."""
        ident = super().project(*args, **kwargs)
        recent_backup(self.made)
        return ident

    def test_run_is_refused(self) -> None:
        """No job is recorded, nothing of the user runs, and it is stopped again."""
        self.project()
        ports = [{"host_port": 8000}]
        self.fake.set_sandbox(NAME, status="stopped", ports=ports)
        result = self.made.run("run", "--project", PROJECT, "--", "make")
        data = jsoncheck.check(result.stdout, result.code)
        self.made.settle()
        self.assertEqual(result.code, 8, f"{data}\n{result.stderr}")
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"), data)
        self.assertEqual([f["check"] for f in data["findings"]], ["published-port"])
        self.assertEqual([c for c in self.calls("exec") if "make" in c], [])
        self.assertEqual((len(self.calls("stop")), self.status()), (1, "stopped"))
        jobs = contract.paths().project(PROJECT) / "jobs"
        self.assertEqual(list(jobs.glob("*.json")), [])

    def checking_often(self) -> None:
        """Let a worker repeat its checks every second."""
        limits = {**common.SHORT_LIMITS, "check_interval_s": 1}
        config = {"format": contract.FORMAT, "limits": limits}
        contract.paths().config.write_text(json.dumps(config), "utf-8")

    def started(self, *argv: str) -> str:
        """Start a job and return its id."""
        result = self.made.run("run", "--project", PROJECT, "--", *argv)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 0, f"{data}\n{result.stderr}")
        return str(data["job"]["id"])

    def test_run_without_an_mcp_list(self) -> None:
        """The start brings the list back; the worker's checks pass (T-07)."""
        self.project()
        self.checking_often()
        self.fake.set_sandbox(NAME, status="stopped", unlisted=True)
        self.fake.on("exec", contains="make", delay=4)
        job = self.started("make")
        self.made.settle()
        self.assertEqual(self.job_record(job)["state"], "succeeded")
        self.assertEqual(self.calls("stop"), [])
        words = [call[0] for call in (c["argv"] for c in self.fake.calls())]
        after = words[max(i for i, word in enumerate(words) if word == "exec") :]
        self.assertIn("inspect", after)  # checked while the job ran

    def test_a_job_whose_sandbox_loses_its_list(self) -> None:
        """A running sandbox without a list counts as exposed."""
        self.project()
        self.checking_often()
        self.fake.on("exec", contains="make", hang=True)
        job = self.started("make")
        self.fake.wait_for_call("make")
        self.fake.set_sandbox(NAME, unlisted=True)
        self.made.settle()
        record = self.job_record(job)
        self.assertEqual(record["state"], "failed", record)
        self.assertIn("may have an MCP server", record["message"])
        self.assertEqual(self.status(), "stopped")

    def test_one_that_kept_running_through_a_daemon_restart(self) -> None:
        """It has no list: it is stopped, started again and then used."""
        self.project()
        self.fake.set_sandbox(NAME, unlisted=True)
        result = self.made.run("exec", "--project", PROJECT, "--", "make")
        data = jsoncheck.check(result.stdout, result.code)
        self.made.settle()
        self.assertEqual(result.code, 0, f"{data}\n{result.stderr}")
        self.assertIn("was stopped at once", " ".join(data["warnings"]))
        self.assertEqual(len([c for c in self.calls("exec") if "make" in c]), 1)
        self.assertEqual(len(self.calls("stop")), 1)

    def test_a_failing_registry_does_not_leave_one_running(self) -> None:
        """One that runs without a list is stopped without asking the registry."""
        self.project()
        self.fake.set_sandbox(NAME, unlisted=True, ports=[{"host_port": 8000}])
        self.fake.on("mcp", "ls", exit=1)
        result = self.made.run("exec", "--project", PROJECT, "--", "make")
        data = jsoncheck.check(result.stdout, result.code)
        self.made.settle()
        self.assertEqual(result.code, 10, f"{data}\n{result.stderr}")
        self.assertEqual([c for c in self.calls("exec") if "make" in c], [])
        self.assertEqual((len(self.calls("stop")), self.status()), (1, "stopped"))

    def test_run_before_a_first_start(self) -> None:
        """No MCP state until the sandbox is started; then it runs."""
        self.project()
        self.fake.set_sandbox(NAME, status="stopped", cold=True)
        result = self.made.run("run", "--project", PROJECT, "--", "make")
        data = jsoncheck.check(result.stdout, result.code)
        self.made.settle()
        self.assertEqual(result.code, 0, f"{data}\n{result.stderr}")
        self.assertEqual(len([c for c in self.calls("exec") if "make" in c]), 1)

    def test_stopped_again_while_checked(self) -> None:
        """A check of a stopped sandbox says nothing about its ports."""
        self.project()
        self.fake.set_sandbox(NAME, status="stopped")

        def check(_ctx: contract.Context, _project: str) -> None:
            # Another command stopped it in the meantime.
            self.fake.set_sandbox(NAME, status="stopped")

        with mock.patch.object(defaults, "require_ready", check):
            with self.assertRaises(contract.CabinError) as caught:
                recovery.start_checked(self.context(), PROJECT, False)
        self.assertEqual(caught.exception.code, contract.Exit.TEMPORARY)
        self.assertTrue(caught.exception.retryable)


class RepairTest(RecoveryCase):
    """``cabin1 repair``."""

    def test_nothing_to_do(self) -> None:
        """Success, also a second time, with and without a project."""
        self.project()
        for argv in (("repair",), ("repair", "--project", PROJECT)):
            code, data = self.cabin1(*argv)
            self.assertEqual((code, data["changed"]), (0, "no"), data)
            self.assertEqual(data["repaired"], [])

    def test_unknown_project(self) -> None:
        """Exit code 4."""
        code, data = self.cabin1("repair", "--project", "t-none")
        self.assertEqual(code, contract.Exit.NOT_FOUND, data)

    def test_unrecorded_sandbox(self) -> None:
        """T-63: created but the ID was never recorded; the owner decides."""
        self.record(PROJECT, None)
        self.fake.add_sandbox(NAME)
        with self.assertRaises(contract.CabinError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
        self.assertIn(NAME, " ".join(data["left_to_owner"]))
        self.assertEqual(self.changes(), [])
        self.assertIsNone(self.loaded()["sandbox_id"])

    def test_sandbox_made_by_hand(self) -> None:
        """T-63: a cabin1 name without a record is reported, not removed."""
        self.fake.add_sandbox("cabin1-t-9")
        for argv in (("repair",), ("repair", "--project", "t-9")):
            code, data = self.cabin1(*argv)
            self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
            self.assertIn("cabin1-t-9", " ".join(data["left_to_owner"]))
        self.assertEqual(self.changes("cabin1-t-9"), [])
        self.assertIsNone(state.load_project("t-9", []))

    def test_removed_sandbox_blocks_only_its_project(self) -> None:
        """T-54: reported to the owner; the other project is repaired."""
        self.project()
        self.project(OTHER, deny=False)
        self.fake.remove_sandbox(NAME)
        code, data = self.cabin1("repair")
        self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
        self.assertIn(NAME, " ".join(data["left_to_owner"]))
        self.assertIn(OTHER_NAME, " ".join(data["repaired"]))
        self.assertEqual(data["changed"], "yes")

    def test_what_it_may_not_fix(self) -> None:
        """A wrong resource limit stays for the owner."""
        self.project()
        self.fake.set_sandbox(NAME, cpus=8)
        code, data = self.cabin1("repair", "--project", PROJECT)
        self.assertEqual((code, data["next"]), (8, "ask_owner"), data)
        self.assertEqual(self.calls("rm"), [])

    def test_settles_interrupted_work(self) -> None:
        """The recovery of the interrupted command runs."""
        self.project()

        def recover(
            _ctx: contract.Context, _record: contract.OperationRecord
        ) -> list[str]:
            return ["recovered it"]

        command = contract.Command(
            name="work",
            handler=contract.Stub("C9"),
            lock=contract.Lock.EXCLUSIVE,
            steps=("one",),
            options=(),
            example=(),
            recover=recover,
        )
        ctx = contract.Context(command, {"project": PROJECT})
        with contextlib.suppress(KeyboardInterrupt):
            with operations.operation(ctx, PROJECT, NAME, None):
                raise KeyboardInterrupt
        registry = contract.Registry.of([command])
        with mock.patch.object(contract, "discover", lambda: registry):
            code, data = self.cabin1("repair")
        self.assertEqual((code, data["repaired"]), (0, ["recovered it"]), data)
        self.assertEqual(operations.unfinished(PROJECT, []), [])
        self.assertEqual(self.status(), "stopped")

    def test_repairs_of_other_modules(self) -> None:
        """``REPAIRS`` run, with the project or None."""
        self.project()
        asked: list[str | None] = []

        def fix(_ctx: contract.Context, project: str | None) -> list[str]:
            asked.append(project)
            return ["fixed elsewhere"]

        declared = contract.declared

        def with_fix(attribute: str) -> list[Any]:
            return [(fix,)] if attribute == "REPAIRS" else declared(attribute)

        with mock.patch.object(contract, "declared", with_fix):
            self.assertIn("fixed elsewhere", self.prepare())
            _, data = self.cabin1("repair")
        self.assertIn("fixed elsewhere", data["repaired"])
        self.assertEqual(asked, [PROJECT, None])


if __name__ == "__main__":
    unittest.main()
